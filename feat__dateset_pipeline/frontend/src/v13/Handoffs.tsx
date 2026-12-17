import { useSearchParams } from "react-router-dom";
import { useEffect, useState } from "react";
import { newUuid } from "../uuid";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import type { Job } from "../types";
import { Empty, ErrorNotice, PageHeader, Panel, QueryState } from "../components/Common";
import { safeText } from "../format";
import { apiUrl } from "../api";
import { apiV2, listV2 } from "./api";
import { S2Continuation } from "./S2Continuation";
import type { V13Import } from "./types";

interface FileRecord {sha256: string; rows?: number; line_count?: number}
interface ReceiptRecord {receipt_id: string; status: string; reviewer: string; reviewed_at: string; evidence_ref: string}
interface V13Handoff {
  native_s5?: boolean;
  id: string; import_id: string; mode: string; status: string; external_status: string;
  business_batch_id?: string | null;
  snapshot_hash?: string; external_alignment?: string;
  blocked_reasons?: string[];
  manifest_sha256?: string;
  manifest?: {files?: Record<string,FileRecord>; manifest_line_count?: number; verified_evidence_ref?: {sha256: string}; [key:string]:unknown} | null;
  receipts?: ReceiptRecord[];
}

interface ExportReport {
  full_dual?:boolean;
  pair_queue?:{unit_id:string;unit_index_id:string;outcome:string;issue_status?:string;decision?:string;expert_assigned?:boolean;verified:boolean}[];
  revision_queue?:{unit_id:string;unit_index_id:string;reasons:string[];final_revision?:string;grade_method?:"EXPERT"|"DUAL_CONSENSUS";requires_s3?:boolean}[];
  quality?:{dataset:string;batch_id:string;action:string;kappa:number|null;grade_decisions?:Record<string,string>}[];
  paired_completed?:number;
  N: number;
  n: number;
  m?: number;
  verification_completed: number;
  observation_completed: number;
  content_ready: boolean;
  content_blockers?: string[];
}

function explain(code:string){
  const [key,n]=code.split(":");
  return ({LEGACY_UPGRADE_REQUIRED:"请在新版候选接入中转入全量双标。",VERIFICATION_INCOMPLETE:"还有 "+n+" 题没有当前版本的有效核实记录，请逐题核对。",
    OBSERVATION_CONTENT_FINDINGS:"有 "+n+" 题的观测结果存在未解决的内容问题，可能与未核实题重叠。",
    FORMAL_OBSERVATION_NOT_PASSED:n+" 的历史抽样观测未满足正式条件。请查看原始 κ、处置状态及算法版本。",
    OPEN_MATERIAL_ISSUES:"有 "+n+" 个未关闭工单，请运营分派专家或处理材料问题。",
    UNRESOLVED_REVISIONS:"有 "+n+" 个修订等待复验或未通过。",
    FULL_DUAL_SUBMISSIONS_INCOMPLETE:"尚未收齐两席独立判断和复核。",
    OBSERVATION_NOT_CALCULATED:n+" 待汇总批次一致性。",
    SPECIALIZED_APPROVAL_REQUIRED:n+" 缺少正式交接规则和 S5 接收依据，请在当前任务配置审批并冻结。",
    SPECIALIZED_VOCABULARY_REQUIRED:n+" 缺少冻结的已批准词表。",
    FULL_DUAL_NOT_APPLICABLE:n+" 无适用的答案要点 κ，须具备已批准的专项双人验收规则。",
    FULL_DUAL_CONSTANT_RATER_REVIEW:n+" 存在单方恒定标注，需仲裁并安排新轮。",
    FULL_DUAL_ARBITRATE_RELABEL:n+" 需仲裁、校准和重标。",
  } as Record<string,string>)[key]??"";
}

const RECEIPT_OPEN = ["HANDOFF_SENT", "S5_RECEIVED", "S5_PARTIAL_ACK", "S5_ACK", "S5_NACK"];

function HandoffFiles({handoff,canWrite,businessBatchId}:{handoff:V13Handoff;canWrite:boolean;businessBatchId?:string}) {
  const client=useQueryClient();
  const detail=useQuery({queryKey:["v13","handoff",handoff.id],queryFn:({signal})=>apiV2<V13Handoff>(`/handoffs/${handoff.id}`,{signal}),enabled:!handoff.manifest || handoff.mode==="formal"});
  const [destination,setDestination]=useState(""),[evidence,setEvidence]=useState(""),[digest,setDigest]=useState("");
  const [error,setError]=useState<Error|null>(null),[pending,setPending]=useState(false);
  const [idempotencyKey]=useState(newUuid);
  const [receiptText, setReceiptText] = useState("");
  const [receiptPending, setReceiptPending] = useState(false);
  const [receiptError, setReceiptError] = useState<Error | null>(null);
  const record=detail.data??handoff;
  const batchId=record.business_batch_id??handoff.business_batch_id??businessBatchId;
  const files=record.manifest?.files??{};
  async function sent() {
    setPending(true);
    setError(null);
    try {
      await apiV2(`/handoffs/${record.id}/sent`, {method:"POST", body:{
        idempotency_key:idempotencyKey, snapshot_hash:record.snapshot_hash,
        destination_ref:destination, evidence_ref:evidence, evidence_sha256:digest,
      }});
      await refresh();
    } catch (e) {setError(e instanceof Error ? e : new Error("发送证据登记失败"));}
    finally {setPending(false);}
  }
  async function refresh() {
    await Promise.all([
      client.invalidateQueries({queryKey:["v13","handoffs"]}),
      client.invalidateQueries({queryKey:["v13","handoff",record.id]}),
    ]);
  }
  async function registerReceipt() {
    setReceiptPending(true);
    setReceiptError(null);
    try {
      const envelope: {receipt?: unknown; signature?: unknown} | null = JSON.parse(receiptText);
      if (!envelope?.receipt || typeof envelope.receipt !== "object" ||
          typeof envelope.signature !== "string" || !/^[0-9a-f]{64}$/.test(envelope.signature)) {
        throw new Error("请粘贴 S5 发回的回执 JSON（含 receipt 和 signature）。");
      }
      await apiV2(`/handoffs/${record.id}/receipts/register`, {method:"POST", body:envelope});
      setReceiptText("");
      await refresh();
    } catch (e) {setReceiptError(e instanceof Error ? e : new Error("登记回执失败"));}
    finally {setReceiptPending(false);}
  }
  return <Panel title={`${record.mode} · ${record.status}`}>
    <p className="mono tiny">交接 {record.id} · 来源 {record.import_id}</p>
    {batchId && <p>业务批次 {batchId}</p>}
    <p>接收方状态：{record.external_status??record.external_alignment??"尚无真实回执"}</p>
    {record.blocked_reasons?.map(reason=><p key={reason} className="notice warm">{reason}</p>)}
    <ErrorNotice error={detail.error}/>
    {Object.keys(files).length ? <div className="table-scroll"><table>
      <thead><tr><th>已封存文件</th><th>行数</th><th>SHA256</th></tr></thead>
      <tbody>{Object.entries(files).map(([name,file])=><tr key={name}>
        <td><a href={apiUrl(`/handoffs/${encodeURIComponent(record.id)}/files/${encodeURIComponent(name)}`, "v2")} download>{name}</a></td>
        <td>{file.rows??file.line_count??"—"}</td><td className="tiny mono">{file.sha256}</td>
      </tr>)}</tbody>
    </table></div> : <p className="muted">后台任务完成并校验摘要后显示下载入口。</p>}
    {record.manifest&&<p><a className="button primary" href={apiUrl(`/handoffs/${record.id}/archive.zip`,"v2")} download>下载{record.mode==="formal"?"正式 S4 → S5":"演示"} ZIP</a></p>}
    {record.manifest && <p><a href={apiUrl(`/handoffs/${record.id}/files/s4_handoff_manifest.json`, "v2")} download>下载交接清单</a>
      {record.manifest.manifest_line_count !== undefined && ` · ${record.manifest.manifest_line_count} 行`}</p>}
    {record.manifest_sha256 && <p className="mono tiny">清单 SHA256 {record.manifest_sha256}</p>}
    {record.manifest?.verified_evidence_ref && <p><a href={apiUrl(
      `/handoffs/${record.id}/evidence/${record.manifest.verified_evidence_ref.sha256}`, "v2")} download>下载受控证据索引</a></p>}
    <details><summary>查看交接清单</summary><pre className="v13-safe-material">{safeText(record.manifest)}</pre></details>
    {record.native_s5 && record.status === "EXPORTED_FORMAL" && <p>正式快照已进入 S5 待审核列表。平台内入库无需登记外发，签核后自动同步回执。</p>}
    {canWrite && record.snapshot_hash && !record.status.startsWith("S5_") && <details>
      <summary>登记已经发生的发送证据</summary>
      <p>{record.native_s5 && record.status === "EXPORTED_FORMAL" && "登记外发会移出内置待审核列表。"}实际发送后，请填写接收方和发送证据。</p>
      <label>接收方引用<input aria-label="接收方引用" value={destination} placeholder="receiver:受控编号" onChange={e=>setDestination(e.target.value)}/></label>
      <label>发送证据引用<input aria-label="发送证据引用" value={evidence} placeholder="evidence:受控编号" onChange={e=>setEvidence(e.target.value)}/></label>
      <label>发送证据SHA256<input aria-label="发送证据SHA256" value={digest} onChange={e=>setDigest(e.target.value)}/></label>
      <button className="button" disabled={pending||!destination.trim()||!evidence.trim()||! /^[0-9a-f]{64}$/.test(digest)} onClick={()=>void sent()}>登记实际发送证据</button>
      <ErrorNotice error={error}/>
    </details>}
    {canWrite && record.mode === "formal" && RECEIPT_OPEN.includes(record.status) && <details>
      <summary>登记 S5 签名回执</summary>
      <label>S5 签名回执 JSON<textarea value={receiptText} rows={5} onChange={event=>setReceiptText(event.target.value)}/></label>
      <button className="button" disabled={receiptPending || !receiptText.trim()} onClick={()=>void registerReceipt()}>提交 S5 签名回执</button>
      <ErrorNotice error={receiptError}/>
    </details>}
    {!!record.receipts?.length && <details><summary>查看 S5 回执历史</summary><ul>
      {record.receipts.map(receipt=><li key={receipt.receipt_id}>
        {receipt.status} · {receipt.receipt_id} · {receipt.reviewer} · {receipt.reviewed_at} · {receipt.evidence_ref}
      </li>)}
    </ul></details>}
  </Panel>;
}

export function V13Handoffs({canWrite}:{canWrite:boolean}) {
  const client=useQueryClient();
  const handoffs=useQuery({queryKey:["v13","handoffs"],queryFn:({signal})=>listV2<V13Handoff>("/handoffs",signal)});
  const imports=useQuery({queryKey:["v13","imports"],queryFn:({signal})=>listV2<V13Import>("/imports",signal)});
  const [params]=useSearchParams();
  const [importId,setImportId]=useState(params.get("source")??"");const [jobId,setJobId]=useState("");const [pending,setPending]=useState(false);const [error,setError]=useState<Error|null>(null);
  const [supplementalIds, setSupplementalIds] = useState<string[]>([]);
  const selected = imports.data?.items.find(item=>item.id===importId);
  const formal = selected?.mode === "formal";
  const returned = selected?.status === "RETURNED_TO_S2";
  const report=useQuery({queryKey:["v13","handoff-readiness",importId],
    queryFn:({signal})=>apiV2<ExportReport>(`/imports/${importId}/report`,{signal}),
    enabled:canWrite && formal && !returned});
  const job=useQuery({queryKey:["v13","job",jobId],queryFn:({signal})=>apiV2<Job>(`/jobs/${jobId}`,{signal}),enabled:!!jobId,refetchInterval:query=>query.state.data&&["SUCCEEDED","DONE","FAILED"].includes(query.state.data.state)?false:2000});
  useEffect(()=>{if(job.data&&["SUCCEEDED","DONE"].includes(job.data.state))void client.invalidateQueries({queryKey:["v13","handoffs"]});},[client,job.data]);
  const queue=report.data?.revision_queue??[];
  const rechecks=queue.filter(row=>row.requires_s3);
  const direct=queue.filter(row=>row.grade_method);
  const needsSource=formal && rechecks.length>0;
  const sources=imports.data?.items.filter(item=>item.id!==importId&&item.mode==="formal"&&item.status!=="RETURNED_TO_S2")??[];
  const selectedPackages=handoffs.data?.items.filter(item=>!importId||item.import_id===importId)??[];
  const running=!!jobId&&!job.error&&(!job.data||!["SUCCEEDED","DONE","FAILED"].includes(job.data.state));
  async function create() {
    setPending(true);setError(null);
    try{const result=await apiV2<{job_id:string}>("/handoffs",{method:"POST",body:{
      import_id:importId, ...(needsSource && supplementalIds.length ? {s3_revalidation_import_ids:supplementalIds} : {}),
    }});setJobId(result.job_id);await client.invalidateQueries({queryKey:["v13","handoffs"]});}catch(e){setError(e instanceof Error?e:new Error("交接包生成失败"));}finally{setPending(false);}
  }
  return <><PageHeader title="新版过程交接包" description="N条核实记录与n条IAA分别保存；下载不代表已发送或S5已接收。"/>
    <Panel title={canWrite ? "生成受控快照" : "查看来源批次"}>
      <label>来源批次<select aria-label="交接来源批次" value={importId} onChange={event=>{
        setImportId(event.target.value);
        setSupplementalIds([]);
        setJobId("");
        setError(null);
      }}><option value="">请选择来源批次</option>
        {imports.data?.items.map(item=><option key={item.id} value={item.id}>{item.batch_id} · {item.source_revision} · {item.mode}</option>)}
      </select></label>
      {returned && <p><a className="button" href={apiUrl(`/imports/${importId}/return-evidence`, "v2")} download>下载退回证据</a></p>}
      {formal && canWrite && !returned && <>
        {report.data && <p>有效核实 {report.data.verification_completed}/{report.data.N} · {report.data.full_dual?
          `全量双标 ${report.data.paired_completed??report.data.observation_completed}/${report.data.N}`:
          `历史抽样双标 ${report.data.observation_completed}/${report.data.n}`}
          {report.data.m !== undefined && ` · κ 要点数 ${report.data.m}`}</p>}
        {report.data&&<div className="notice info">
          <strong>{report.data.content_ready?(needsSource?(supplementalIds.length?"生成时将核对所选来源的逐题通过记录":"请补充实质修订的 S3 通过记录"):"已满足内容交接条件"):"待完成核实或处理阻塞项"}</strong>
          {report.data.full_dual&&<p>双人一致改级 {direct.filter(r=>r.grade_method==="DUAL_CONSENSUS").length} 题 · 专家改级 {direct.filter(r=>r.grade_method==="EXPERT").length} 题 · 需 S3 复验 {rechecks.length} 题</p>}
          {direct.length>0&&<p>已确认的纯等级调整随 ZIP 交给 S5，无需回 S3。交接包保留原始 S3 记录、双方意见和最终等级。</p>}
          <button type="button" className="button" disabled={report.isFetching} onClick={()=>{void report.refetch();void imports.refetch();void handoffs.refetch();}}>刷新交接检查</button>
        </div>}
        {report.data?.content_blockers?.map(reason=><div key={reason} className="notice warm"><strong>{explain(reason)}</strong><div>{reason}</div></div>)}
        {report.data?.quality?.map(q=><p key={q.batch_id}>{q.dataset} · 原始 κ {q.kappa??"无定义"} · {({PERFECT_SINGLE_CLASS:"双方同判单一类别，一致性通过",NORMAL:"一致性通过",
            NOT_APPLICABLE:"答案要点 κ 不适用",CONSTANT_RATER_REVIEW:"单方恒定，待仲裁",
            ARBITRATE_RELABEL:"待仲裁重标",RETURN_TO_S2:"已退回 S2",UNDEFINED:"缺少可计算数据"} as Record<string,string>)[q.action]??q.action} <a href={"#/v13/batches/"+q.batch_id}>查看观测与处置</a>
          {q.grade_decisions&&<> · 一致改级 {Object.values(q.grade_decisions).filter(x=>x==="CONSENSUS").length} 题 · 曾转专家 {Object.values(q.grade_decisions).filter(x=>x==="EXPERT").length} 题</>}</p>)}
        {!!report.data?.pair_queue?.length&&<details><summary>逐题双标汇总 · {report.data.pair_queue.length} 题</summary>
          <div className="table-scroll"><table><thead><tr><th>题号</th><th>逐题结果</th><th>操作</th></tr></thead><tbody>
            {report.data.pair_queue.map(row=><tr key={row.unit_index_id}><td>{row.unit_id}</td><td>{
              row.verified?"有效核实":row.decision==="REVISE"?"已裁定修订，查看后续处理":row.decision==="KEEP"?"已裁定保留，待批次汇总":
              row.outcome==="EXPERT"?(row.expert_assigned?"专家处理中":"待分派专家"):
              row.outcome==="MATERIAL"?"待处理材料":row.outcome==="REPAIR"?"待实质修订":row.outcome==="CONSENSUS"?"双方同意改级，待批次汇总":"双人通过，待批次汇总"
            }</td><td>{row.outcome!=="VERIFIED"&&<a href={"#/v13/governance?source="+encodeURIComponent(importId)+"&unit="+encodeURIComponent(row.unit_index_id)}>处理本题</a>}</td></tr>)}
          </tbody></table></div>
        </details>}
        {!!report.data?.revision_queue?.length&&<div className="panel">
          <h3>逐题核对与修订 · {report.data.revision_queue.length} 题</h3>
          <p>同一题合并展示。只有双方同版同意且仅涉及文档等级时自动改级。意见不同由独立专家裁决。</p>
          {report.data.revision_queue.map(row=><div key={row.unit_index_id} className="desk-actions">
            <strong>{row.unit_id}</strong><span>{row.reasons.join(" · ")||(row.grade_method==="EXPERT"?"专家裁定改级 · 直接交接":row.grade_method==="DUAL_CONSENSUS"?"双人一致改级 · 直接交接":row.requires_s3?"实质修订 · 需 S3 复验":"已签署新版")}</span>
            {canWrite&&<a href={"#/v13/governance?source="+encodeURIComponent(importId)+"&unit="+encodeURIComponent(row.unit_index_id)}>查看原意见与修订</a>}
          </div>)}
          {needsSource&&<>
            <p>下载文件只含需复验的题目。请在<a href="#/v13/imports">新版候选接入</a>导入 S3 复验结果，刷新交接检查后勾选对应来源。</p>
            <a download href={apiUrl(`/imports/${importId}/revised-units.jsonl`,"v2")}>下载需 S3 复验的修订（{rechecks.length} 题）</a></>}
        </div>}
        <ErrorNotice error={report.error}/>
        {needsSource&&<fieldset><legend>补充 S3 正式复验来源</legend>
          {!sources.length&&<p>暂无其他正式来源可选。</p>}
          {sources.map(item=>
            <label key={item.id}><input type="checkbox" checked={supplementalIds.includes(item.id)} onChange={event=>
              setSupplementalIds(current=>event.target.checked ? [...current,item.id] : current.filter(id=>id!==item.id))}/>
              {item.batch_id} · {item.source_revision}
            </label>)}
        </fieldset>}
      </>}
      {canWrite && !returned && <button type="button" className="button primary"
        disabled={pending || running || !importId || (needsSource&&!supplementalIds.length) || (formal && (report.isFetching || report.isError || report.data?.content_ready !== true))}
        onClick={()=>void create()}>{formal ? "生成正式 S4→S5 交接包" : "生成新版过程交接包"}</button>}
      <ErrorNotice error={imports.error??error}/>
      {jobId&&<div className="notice info"><p>后台任务：{job.data?.state??"等待查询"}</p><p className="mono tiny">{jobId}</p>
        {job.data?.error_message&&<p>{job.data.error_message}</p>}<ErrorNotice error={job.error}/></div>}
    </Panel>
    {selected && returned && <S2Continuation key={selected.id} source={selected} imports={imports.data?.items ?? []}
      handoffImportIds={new Set(handoffs.data?.items.map(item => item.import_id))} canWrite={canWrite}/>}
    <QueryState pending={handoffs.isPending} error={handoffs.error}>
      {selectedPackages.length ? selectedPackages.map(item=><HandoffFiles key={item.id} handoff={item} canWrite={canWrite}
        businessBatchId={imports.data?.items.find(source => source.id === item.import_id)?.batch_id}/>)
        : <Panel><Empty title="尚无新版交接快照"/></Panel>}
    </QueryState>
  </>;
}
