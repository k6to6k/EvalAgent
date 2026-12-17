import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ErrorNotice, Panel, QueryState } from "../components/Common";
import { apiV2 } from "./api";
import type { V13Import } from "./types";

interface ReceiptInput {
  s2_batch_id: string;
  s2_source_revision: string;
  receipt_ref: string;
  receipt_sha256?: string;
}

interface Receipt extends ReceiptInput {
  recorded_at: string;
}

interface Successor {
  id: string;
  batch_id: string;
  source_revision: string;
  total_units: number;
  comparison_count: number;
}

interface Continuation {
  receipt: Receipt | null;
  successors: Successor[];
}

interface ComparisonInput {
  previous_unit_id: string;
  from_revision: string;
  to_revision: string;
  change_summary: string;
  s3_evidence_ref?: string;
  s4_evidence_ref?: string;
}

interface Comparison extends ComparisonInput {
  recorded_at: string;
}

interface UnitRevision {
  unit_id: string;
  content_revision: string;
}

interface CorrectedUnit extends UnitRevision {
  unit_index_id: string;
  comparison: Comparison | null;
}

interface Comparisons {
  original_units: UnitRevision[];
  items: CorrectedUnit[];
}

const continuationKey = (id: string) => ["v13", "s2-continuation", id];
const comparisonKey = (id: string) => ["v13", "s2-version-comparisons", id];
const importPath = (id: string) => `/imports/${encodeURIComponent(id)}`;

function ReceiptForm({ sourceId, receipt }: { sourceId: string; receipt: Receipt | null }) {
  const client = useQueryClient();
  const [batchId, setBatchId] = useState(receipt?.s2_batch_id ?? "");
  const [revision, setRevision] = useState(receipt?.s2_source_revision ?? "");
  const [reference, setReference] = useState(receipt?.receipt_ref ?? "");
  const [digest, setDigest] = useState(receipt?.receipt_sha256 ?? "");
  const save = useMutation({
    mutationFn: (body: ReceiptInput) => apiV2<Receipt>(`${importPath(sourceId)}/s2-receipt`, { method: "PUT", body }),
    onSuccess: () => client.invalidateQueries({ queryKey: continuationKey(sourceId) }),
  });
  const sha256 = digest.trim().toLowerCase();
  const validDigest = !sha256 || /^[0-9a-f]{64}$/.test(sha256);
  const canSave = batchId.trim() && revision.trim() && reference.trim() && validDigest;

  return <form onSubmit={event => {
    event.preventDefault();
    if (canSave && !save.isPending) save.mutate({
      s2_batch_id: batchId.trim(), s2_source_revision: revision.trim(), receipt_ref: reference.trim(),
      ...(sha256 ? { receipt_sha256: sha256 } : {}),
    });
  }}>
    <fieldset className="form-stack" disabled={save.isPending}>
      <legend>{receipt ? "更新接收回执" : "登记接收回执"}</legend>
      <div className="form-grid">
        <label>S2 接收批次编号<input value={batchId} required onChange={event => setBatchId(event.target.value)}/></label>
        <label>S2 来源修订<input value={revision} required onChange={event => setRevision(event.target.value)}/></label>
        <label>S2 回执引用<input value={reference} required onChange={event => setReference(event.target.value)}/></label>
        <label>S2 回执 SHA256（可选）<input value={digest} onChange={event => setDigest(event.target.value)} aria-invalid={!validDigest}/></label>
      </div>
      {!validDigest && <p className="muted">SHA256 应为 64 位十六进制字符。</p>}
      <div><button type="submit" className="button" disabled={!canSave}>保存 S2 接收回执</button></div>
      <ErrorNotice error={save.error}/>
    </fieldset>
  </form>;
}

function RevisionValue({ label, value }: { label: string; value: string }) {
  return <p>{label} <code className="tiny v13-safe-material">{value}</code></p>;
}

function ComparisonEditor({ sourceId, successorId, originals, unit }: {
  sourceId: string;
  successorId: string;
  originals: UnitRevision[];
  unit: CorrectedUnit;
}) {
  const client = useQueryClient();
  const [originalId, setOriginalId] = useState(unit.comparison?.previous_unit_id ?? originals.find(item => item.unit_id === unit.unit_id)?.unit_id ?? "");
  const [summary, setSummary] = useState(unit.comparison?.change_summary ?? "");
  const [s3, setS3] = useState(unit.comparison?.s3_evidence_ref ?? "");
  const [s4, setS4] = useState(unit.comparison?.s4_evidence_ref ?? "");
  const original = originals.find(item => item.unit_id === originalId);
  const save = useMutation({
    mutationFn: (body: ComparisonInput) => apiV2<Comparison>(`${importPath(successorId)}/s2-version-comparisons/${encodeURIComponent(unit.unit_index_id)}`, { method: "PUT", body }),
    onSuccess: () => Promise.all([
      client.invalidateQueries({ queryKey: comparisonKey(successorId) }),
      client.invalidateQueries({ queryKey: continuationKey(sourceId) }),
      client.invalidateQueries({ queryKey: ["v13", "handoff-readiness", successorId] }),
    ]),
  });

  return <form onSubmit={event => {
    event.preventDefault();
    if (original && summary.trim() && !save.isPending) save.mutate({
      previous_unit_id: original.unit_id, from_revision: original.content_revision, to_revision: unit.content_revision,
      change_summary: summary.trim(),
      ...(s3.trim() ? { s3_evidence_ref: s3.trim() } : {}),
      ...(s4.trim() ? { s4_evidence_ref: s4.trim() } : {}),
    });
  }}>
    <fieldset className="form-stack" disabled={save.isPending}>
      <legend>{unit.unit_id} 版本比较</legend>
      <label>原批次题目<select aria-label="原批次题目" value={originalId} required onChange={event => setOriginalId(event.target.value)}>
        <option value="">请选择原批次题目</option>
        {originals.map(item => <option key={item.unit_id} value={item.unit_id}>{item.unit_id}</option>)}
      </select></label>
      {original && <RevisionValue label="原内容版本" value={original.content_revision}/>}
      <RevisionValue label="订正内容版本" value={unit.content_revision}/>
      <label>变更摘要<textarea rows={3} value={summary} required onChange={event => setSummary(event.target.value)}/></label>
      <div className="form-grid">
        <label>S3 回验证据引用（可选）<input value={s3} onChange={event => setS3(event.target.value)}/></label>
        <label>S4 核实证据引用（可选）<input value={s4} onChange={event => setS4(event.target.value)}/></label>
      </div>
      <div><button type="submit" className="button" disabled={!original || !summary.trim()}>保存逐题版本比较</button></div>
      {save.isSuccess && <p role="status" className="muted">逐题版本比较已保存。</p>}
      <ErrorNotice error={save.error}/>
    </fieldset>
  </form>;
}

function SuccessorComparisons({ sourceId, successor, canWrite }: { sourceId: string; successor: Successor; canWrite: boolean }) {
  const [unitId, setUnitId] = useState("");
  const comparisons = useQuery({
    queryKey: comparisonKey(successor.id),
    queryFn: ({ signal }) => apiV2<Comparisons>(`${importPath(successor.id)}/s2-version-comparisons`, { signal }),
  });
  const units = comparisons.data?.items ?? [];
  const unit = units.find(item => item.unit_index_id === unitId) ?? units[0];
  const recorded = unit?.comparison;

  return <QueryState pending={comparisons.isPending} error={comparisons.error}>
    <h3>逐题版本比较</h3>
    <p>已登记 {successor.comparison_count} / {successor.total_units} 题</p>
    <p className="muted">证据引用用于补充追溯。正式交接仍需平台按题目和版本匹配 S3 PASS 回验与 S4 核实。</p>
    {unit && comparisons.data ? <>
      <label>订正题目<select aria-label="订正题目" value={unit.unit_index_id} onChange={event => setUnitId(event.target.value)}>
        {units.map(item => <option key={item.unit_index_id} value={item.unit_index_id}>
          {item.unit_id} · {item.comparison ? (item.comparison.to_revision === item.content_revision ? "已登记" : "版本已变化") : "待登记"}
        </option>)}
      </select></label>
      {recorded && recorded.to_revision !== unit.content_revision &&
        <p className="notice warm">最终版本已变化，请按当前版本重新核对并保存逐题对照。</p>}
      {canWrite ? <ComparisonEditor key={unit.unit_index_id} sourceId={sourceId} successorId={successor.id}
        originals={comparisons.data.original_units} unit={unit}/> : recorded ? <div className="form-stack">
          <p>原批次题目 {recorded.previous_unit_id}</p>
          <RevisionValue label="原内容版本" value={recorded.from_revision}/>
          <RevisionValue label="订正内容版本" value={recorded.to_revision}/>
          <p className="v13-safe-material">变更摘要 {recorded.change_summary}</p>
          <p className="v13-safe-material">S3 回验证据引用 {recorded.s3_evidence_ref || "—"}</p>
          <p className="v13-safe-material">S4 核实证据引用 {recorded.s4_evidence_ref || "—"}</p>
          <p className="muted">登记时间 {recorded.recorded_at}</p>
        </div> : <p className="muted">这道题尚未登记版本比较。</p>}
    </> : <p className="muted">暂无订正题目。</p>}
  </QueryState>;
}

export function S2Continuation({ source, imports, handoffImportIds, canWrite }: {
  source: V13Import;
  imports: V13Import[];
  handoffImportIds: Set<string>;
  canWrite: boolean;
}) {
  const client = useQueryClient();
  const [candidateId, setCandidateId] = useState("");
  const [successorId, setSuccessorId] = useState("");
  const continuation = useQuery({
    queryKey: continuationKey(source.id),
    queryFn: ({ signal }) => apiV2<Continuation>(`${importPath(source.id)}/s2-continuation`, { signal }),
  });
  const link = useMutation({
    mutationFn: (id: string) => apiV2(`${importPath(source.id)}/s2-successors/${encodeURIComponent(id)}`, { method: "PUT" }),
    onSuccess: (_, id) => {
      setCandidateId("");
      setSuccessorId(id);
      return Promise.all([
        client.invalidateQueries({ queryKey: continuationKey(source.id) }),
        client.invalidateQueries({ queryKey: ["v13", "handoff-readiness", id] }),
        client.invalidateQueries({ queryKey: ["v13", "imports"] }),
      ]);
    },
  });
  const receipt = continuation.data?.receipt ?? null;
  const successors = continuation.data?.successors ?? [];
  const selectedSuccessor = successors.find(item => item.id === successorId) ?? successors[0];
  const liveImports = imports.filter(item => item.status !== "RETURNED_TO_S2" && item.status !== "CANCELLED" && !handoffImportIds.has(item.id));
  const linkedIds = new Set(successors.map(item => item.id));
  const candidates = liveImports.filter(item => item.id !== source.id && item.mode === source.mode && !linkedIds.has(item.id));
  const validCandidate = candidates.some(item => item.id === candidateId);

  return <Panel title="退回 S2 后续处理" className="form-stack">
    <QueryState pending={continuation.isPending} error={continuation.error}>
      {receipt ? <div className="form-grid">
        <p>S2 接收批次 {receipt.s2_batch_id}</p><p>S2 来源修订 {receipt.s2_source_revision}</p>
        <p className="v13-safe-material">S2 回执引用 {receipt.receipt_ref}</p>
        {receipt.receipt_sha256 && <RevisionValue label="回执 SHA256" value={receipt.receipt_sha256}/>}
        <p>登记时间 {receipt.recorded_at}</p>
      </div> : <p className="muted">尚未登记 S2 接收回执。</p>}
      {canWrite && !successors.length && <ReceiptForm key={receipt?.recorded_at ?? "new"} sourceId={source.id} receipt={receipt}/>}
      {canWrite && receipt && (candidates.length ? <fieldset className="form-stack" disabled={link.isPending}>
        <legend>关联订正来源</legend>
        <label>待关联的订正来源<select aria-label="待关联的订正来源" value={validCandidate ? candidateId : ""} onChange={event => setCandidateId(event.target.value)}>
          <option value="">请选择已接入的订正来源</option>
          {candidates.map(item => <option key={item.id} value={item.id}>{item.batch_id} · {item.source_revision}</option>)}
        </select></label>
        <div><button type="button" className="button" disabled={!validCandidate} onClick={() => link.mutate(candidateId)}>关联订正来源</button></div>
      </fieldset> : <p className="muted">暂无可关联的订正来源。订正批次从来源接入入口导入后，可在此关联。</p>)}
      <ErrorNotice error={link.error}/>
      {selectedSuccessor ? <>
        <label>已关联的订正来源<select aria-label="已关联的订正来源" value={selectedSuccessor.id} onChange={event => setSuccessorId(event.target.value)}>
          {successors.map(item => <option key={item.id} value={item.id}>{item.batch_id} · {item.source_revision}</option>)}
        </select></label>
        <SuccessorComparisons key={selectedSuccessor.id} sourceId={source.id} successor={selectedSuccessor}
          canWrite={canWrite && liveImports.some(item => item.id === selectedSuccessor.id)}/>
      </> : <p className="muted">尚未关联订正来源。</p>}
    </QueryState>
  </Panel>;
}
