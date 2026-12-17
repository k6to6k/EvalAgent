"""Read-only management projection, not the Report Center's storage or importer."""
from __future__ import annotations

import sqlite3
from collections.abc import Callable, Mapping
from typing import Any

from openkb_eval.evolve.management.common import ApiError, page, parse_pagination, sqlite_json

_NAMES = {'R1': 'CI 门禁', 'R2': '周报', 'R3': '月报', 'R4': '季度报', 'R5': '异常归因', 'R6': '对外汇报包'}
_CAUSES = {'data': '数据问题', 'retrieval': '检索问题', 'extraction': '抽取问题', 'config': '配置问题'}
# Only a host-provided reader may authorize and return a redacted snapshot.
EvidenceReader = Callable[[str, str, str], Mapping[str, Any] | None]


class Reports:
    _SELECT = 'SELECT p.*, r.run_code FROM report p LEFT JOIN run r ON r.id = p.run_id '

    def __init__(self, db: sqlite3.Connection) -> None:
        self.db = db

    def summary(self) -> dict[str, Any]:
        rows = self.db.execute(
            'SELECT * FROM (SELECT report_type, report_code, verdict, summary, created_at, '
            'count(*) OVER (PARTITION BY report_type) AS total, row_number() OVER '
            '(PARTITION BY report_type ORDER BY julianday(created_at) DESC, id DESC) AS pos '
            'FROM report) WHERE pos = 1'
        )
        latest = {row['report_type']: row for row in rows}
        return {'items': [
            {'type': kind, 'name': name, 'total': row['total'] if row else 0,
             'latest': {'report_id': row['report_code'], 'verdict': row['verdict'],
                        'summary': row['summary'], 'at': row['created_at']} if row else None}
            for kind, name in _NAMES.items() for row in (latest.get(kind),)
        ]}

    @staticmethod
    def _row(row: sqlite3.Row) -> dict[str, Any]:
        return {
            'report_id': row['report_code'], 'type': row['report_type'], 'title': row['title'],
            'period': row['period'], 'verdict': row['verdict'], 'status': row['status'],
            'created_at': row['created_at'], 'run_id': row['run_code'],
            'content_format': row['content_format'],
        }

    def list(self, args: Mapping[str, Any]) -> dict[str, Any]:
        limit, offset = parse_pagination(args)
        kind = args.get('type') or None
        if kind is not None and kind not in _NAMES:
            raise ApiError(1002, 'type 只能是 R1–R6')
        status, period = args.get('status') or None, args.get('period') or None
        where = ('WHERE (? IS NULL OR p.report_type = ?) AND (? IS NULL OR p.status = ?) '
                 'AND (? IS NULL OR p.period = ?)')
        params = (kind, kind, status, status, period, period)
        total = self.db.execute('SELECT count(*) FROM report p ' + where, params).fetchone()[0]
        rows = self.db.execute(
            self._SELECT + where + ' ORDER BY julianday(p.created_at) DESC, p.id DESC LIMIT ? OFFSET ?',
            (*params, limit, offset),
        )
        return page([self._row(row) for row in rows], total=total, limit=limit, offset=offset)

    def _find(self, code: str) -> sqlite3.Row:
        report = self.db.execute(self._SELECT + 'WHERE p.report_code = ?', (code,)).fetchone()
        if report is None:
            raise ApiError(2001, '报告不存在')
        return report

    def _original_event(self, report: sqlite3.Row) -> sqlite3.Row | None:
        # An ambiguous event or a diagnostic/retest source is not an original report binding.
        rows = self.db.execute(
            'SELECT e.* FROM event e JOIN run r ON r.id = e.run_id '
            'LEFT JOIN management_run_meta m ON m.run_id = r.id '
            "WHERE e.run_id = ? AND e.adapter_id = r.adapter_id AND r.adapter_id = ? "
            "AND r.status IN ('completed','partial') "
            "AND (m.run_id IS NULL OR m.deleted_at IS NULL) "
            'AND NOT EXISTS (SELECT 1 FROM run_metric rm WHERE rm.run_id = r.id '
            "AND json_extract(rm.caliber_json, '$.diagnostic_id') IS NOT NULL) "
            'AND NOT EXISTS (SELECT 1 FROM event v WHERE v.verification_run_id = r.id) LIMIT 2',
            (report['run_id'], report['adapter_id']),
        ).fetchall()
        return rows[0] if len(rows) == 1 else None

    def _evidence(self, report: sqlite3.Row, event: sqlite3.Row | None) -> list[sqlite3.Row]:
        if report['report_type'] == 'R5' and event is None:
            return []
        return self.db.execute(
            'SELECT e.evidence_code, e.evidence_type, e.created_at FROM report_evidence re '
            'JOIN evidence e ON e.id = re.evidence_id WHERE re.report_id = ? '
            'AND (? != \'R5\' OR e.related_run_id = ?) ORDER BY re.seq, e.id',
            (report['id'], report['report_type'], event['run_id'] if event is not None else None),
        ).fetchall()

    def detail(self, code: str) -> dict[str, Any]:
        report = self._find(code)
        data = {**self._row(report), 'summary': report['summary']}
        if report['report_type'] != 'R5':
            return data
        event = self._original_event(report)
        entries = self._evidence(report, event)
        allowed = {row['evidence_code'] for row in entries}
        attribution = self.db.execute(
            'SELECT * FROM attribution_record WHERE event_id = ? ORDER BY id DESC LIMIT 1',
            (event['id'],),
        ).fetchone() if event is not None else None
        chain = sqlite_json(attribution['evidence_chain_json']) if attribution else None
        refs = {ref for entry in chain if isinstance(entry, dict)
                if isinstance(ref := entry.get('evidence_code', entry.get('evidence_id')), str)
                } if isinstance(chain, list) else set()
        cause = str(attribution['root_cause_class']).lower() if attribution else ''
        verified_root = (attribution is not None and attribution['status'] == 'SUFFICIENT_EVIDENCE'
                         and cause in _CAUSES and bool(refs) and refs <= allowed)
        retest = self.db.execute(
            'SELECT r.run_code FROM run r LEFT JOIN management_run_meta m ON m.run_id = r.id '
            "WHERE r.id = ? AND r.id != ? AND r.adapter_id = ? AND r.status = 'completed' "
            'AND m.deleted_at IS NULL',
            (event['verification_run_id'], event['run_id'], event['adapter_id']),
        ).fetchone() if event is not None else None
        suggestion = None
        if verified_root:
            suggested = self.db.execute(
                'SELECT title FROM change_request WHERE attribution_id = ? ORDER BY id',
                (attribution['id'],),
            ).fetchall()
            suggestion = '；'.join(item['title'] for item in suggested) or None
        return {
            **data, 'phenomenon': event['summary'] if event else None,
            'evidence_chain': [{'id': row['evidence_code'], 'desc': row['evidence_type']}
                               for row in entries],
            'root_cause': {'class': cause, 'label': _CAUSES[cause], 'detail': attribution['hypothesis']}
                          if verified_root else None,
            'suggestion': suggestion,
            'verification': {'run_id': retest['run_code'], 'result': None,
                             'closed_at': event['closed_at']} if retest else None,
        }

    def evidence(self, code: str, ref: str) -> dict[str, Any]:
        report = self._find(code)
        event = self._original_event(report) if report['report_type'] == 'R5' else None
        for row in self._evidence(report, event):
            if row['evidence_code'] == ref:
                return {'id': ref, 'kind': row['evidence_type'], 'created_at': row['created_at']}
        raise ApiError(2001, '报告没有这条可核验的证据')
