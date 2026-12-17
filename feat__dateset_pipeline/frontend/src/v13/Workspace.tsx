import {Reader} from "./Reading";
import {excerpt} from "./excerpt";
import type {ReviewLocator} from "../types";
import "./desk.css";
import { useState, type ReactNode } from "react";
import { useDraftSave } from "./useDraftSave";
import { newUuid } from "../uuid";
import { Link, useNavigate, useParams } from "react-router-dom";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { ErrorNotice, PageHeader, Panel, QueryState, RefreshButton } from "../components/Common";
import { SourceDocument } from "../components/SourceDocument";
import { ApiError } from "../api";
import { safeText } from "../format";
import { datasetNames, guidance } from "./datasets";
import { SpecializedObservations } from "./SpecializedObservations";
import { apiV2 } from "./api";
import { ReviewV3Form } from "./ReviewV3Form";
import { ExtractionEditor } from "./ExtractionEditor";
import { TaskIssue } from "./Governance";
import { SourceLocatorEditor } from "./SourceLocatorEditor";
import type { BlindFact, ReviewV3, V13Task, Verdict } from "./types";

function AssociatedMaterials({material}:{material:V13Task["material"]}) {
  const names:Record<string,string>={key_facts:"关键事实与锚点",reasoning_chain:"多跳链",domain:"业务域",domains:"跨域范围",source_case_ids:"源题标识",resolved_sources:"冻结源题",evaluation_k:"评测K",same_intent_confirmation:"同意图人工确认",source_composition:"源题构成",pair_id:"成对单元组",paired_unit_id:"对应单元"};
  const items=Object.entries(material??{}).filter(([key,value])=>key in names&&value!==null&&value!==undefined);
  if(!items.length)return null;
  return <details><summary>草案关联材料（核实阶段）</summary>{items.map(([key,value])=><div key={key}><strong>{names[key]}</strong><pre className="v13-safe-material">{safeText(value)}</pre></div>)}</details>;
}

function IndependentForm({task,onSave,onSubmit,disabled,selected,locate}:{selected?:ReviewLocator;locate:(ref:ReviewLocator)=>void;task:V13Task;onSave:(data:Record<string,unknown>)=>Promise<void>;onSubmit:(data:Record<string,unknown>)=>Promise<void>;disabled:boolean}) {
  const initial=task.own_submission??task.draft?.payload??{};
  const structured = task.full_dual && task.dataset === "QA-D1";
  const [quality,setQuality] = useState(String(initial.question_quality ?? ""));
  const [facts,setFacts] = useState<BlindFact[]>(Array.isArray(initial.facts) ? initial.facts as BlindFact[] : []);
  const [preview,setPreview] = useState(false);
  const [answer,setAnswer]=useState(typeof initial.answer==="string"?initial.answer:"");
  const [reason,setReason]=useState(typeof initial.reason==="string"?initial.reason:"");
  const [extraction,setExtraction]=useState<ReviewV3["extraction"]>(typeof initial.extraction==="object"&&initial.extraction!==null?initial.extraction as ReviewV3["extraction"]:{gold_entities:[],gold_relations:[]});
  const [pending,setPending]=useState(false),[error,setError]=useState<Error|null>(null),[saved,setSaved]=useState(false);
  const docs=task.material?.contexts??[];
  const issue=structured&&quality&&quality!=="clear";
  const summary=answer.trim()||(issue?"题目异常，暂无法确认答案":facts.map(x=>x.text).join("；"));
  const draft={answer,reason,...(structured?{facts,question_quality:quality}:{}),...(task.dataset==="QA-D6"?{extraction}:{})};
  const autosave=useDraftSave(draft,onSave,!!task.full_dual&&!disabled&&!pending);
  async function perform(seal:boolean) {
    if (pending || autosave.busy) return;
    setError(null);setSaved(false);if(seal&&structured&&!quality){setError(new Error("请明确选择题目质量。"));return;}if(seal&&(!summary.trim()||!reason.trim())){setError(new Error("请填写独立判断及原文依据。"));return;}
    if (seal && structured && facts.some(f=>!f.text.trim() || !f.evidence.length)) {
      setError(new Error("请为每条事实填写内容并关联原文，或删除空行。"));return;
    }
    if (seal && structured && !preview) {setPreview(true);return;}
    setPending(true);try{await(seal?onSubmit:onSave)(seal?{...draft,answer:summary}:draft);autosave.saved();if(!seal)setSaved(true);}catch(e){setError(e instanceof Error?e:new Error("提交失败"));}finally{setPending(false);}
  }
  return <form className="form-stack" onChange={()=>{setPreview(false);setSaved(false);}} onSubmit={e=>{e.preventDefault();void perform(true);}}><h2>独立判断并封存</h2>{autosave.message&&<p className="desk-save" role="status">{autosave.message}</p>}<p className="notice info">{task.workflow_kind==="VERIFICATION"?"主核实：本人本单元独立判断封存后，按同源族屏障释放草案比对。":!task.full_dual?"固定A/B完成本统计批全部独立判断后，由运营统一开放草案复核。":"本人封存后立即复核本题，无需等待另一人。本人仍有同源题未独立作答时，请先完成这些题。"}</p>{task.dataset==="QA-D6"&&<ExtractionEditor text={task.material?.text??task.material?.chunk??""} vocabulary={task.vocabulary} value={extraction??{gold_entities:[],gold_relations:[]}} onChange={setExtraction} disabled={disabled}/>}{structured && <fieldset disabled={disabled || pending}>
    <legend>题目与独立事实</legend>
    <label>题目质量<select value={quality} onChange={e=>setQuality(e.target.value)}>
      <option value="" disabled>请选择题目质量</option><option value="clear">清晰可答</option><option value="ambiguous">有歧义</option>
      <option value="incomplete">材料不足</option><option value="incorrect">前提错误</option>
      <option value="outdated">时效不明</option><option value="expert">需专家判断</option>
    </select></label>
    {issue&&<p className="notice warm">请在依据中记录异常及影响。可以暂存并向运营请求补材或专家协助，无需猜测答案。</p>}
    {selected&&<button type="button" className="button primary" onClick={()=>{setPreview(false);setFacts([...facts,{id:newUuid(),text:excerpt(selected,docs),evidence:[selected]}]);}}>引用为新事实</button>}
    {facts.map((fact,i)=><div key={fact.id} className="label-card">
      <label>事实 {i+1}<textarea placeholder="写明适用条件、范围、例外和单位" value={fact.text} onChange={e=>setFacts(facts.map(x=>x.id===fact.id?{...x,text:e.target.value}:x))}/></label>
      {selected&&<button className="button" type="button" disabled={fact.evidence.some(l=>l.doc_id===selected.doc_id&&l.start===selected.start&&l.end===selected.end)} onClick={()=>{setPreview(false);setFacts(facts.map(x=>x.id===fact.id?{...x,evidence:[...x.evidence,selected]}:x));}}>引用至事实 {i+1}</button>}
      {fact.evidence.map((loc,j)=><button type="button" className="button" key={j} onClick={()=>locate({...loc})}>{loc.doc_id} 回看 · {excerpt(loc,docs).slice(0,30)}</button>)}
      <SourceLocatorEditor label={`事实 ${i+1} 证据`} contexts={task.material?.contexts??[]} value={fact.evidence}
        disabled={disabled} onChange={evidence=>{setPreview(false);setFacts(facts.map(x=>x.id===fact.id?{...x,evidence}:x));}}/>
      <button type="button" onClick={()=>{setPreview(false);setFacts(facts.filter(x=>x.id!==fact.id));}}>删除本条</button>
    </div>)}
    <button className="button" type="button" onClick={()=>{setPreview(false);setFacts([...facts,{id:newUuid(),text:"",evidence:[]}]);}}>新增事实</button>
  </fieldset>}<label>{structured?"独立答案（留空时合并已录入事实）":"独立答案 / 专项判断"}<textarea aria-label="新版独立判断" rows={structured?3:8} value={answer} disabled={disabled} onChange={e=>setAnswer(e.target.value)}/></label><label>所据原文与理由<textarea aria-label="新版独立理由" rows={5} value={reason} disabled={disabled} onChange={e=>setReason(e.target.value)}/></label><ErrorNotice error={error}/>{saved&&<p role="status">独立草稿已保存，尚未封存。</p>}<div className="form-actions"><button className="button" type="button" disabled={disabled||pending} onClick={()=>void perform(false)}>保存独立草稿</button><button className="button primary" type="submit" disabled={disabled||pending}>{structured&&!preview?"预览并封存":"提交并封存独立判断"}</button>
    {preview&&<div className="notice warm">请核对以下内容，封存后不能改写独立判断。
      <p>{summary}</p><p>{reason}</p>{facts.map(x=><div key={x.id}><strong>{x.text}</strong>{x.evidence.map((l,j)=><p key={j}>{l.doc_id} · {excerpt(l,docs)}</p>)}</div>)}
      <button type="button" onClick={()=>setPreview(false)}>返回编辑</button></div>}</div></form>;
}

function SpecializedFormV3({task,onSave,onSubmit,onCancel,disabled}: {
  task: V13Task;
  onSave?: (data: ReviewV3) => Promise<void>;
  onSubmit: (data: ReviewV3) => Promise<void>;
  onCancel?: () => void;
  disabled: boolean;
}) {
  const initial=(task.own_submission??task.draft?.payload??{}) as Partial<ReviewV3>;
  const missingAttackType = task.dataset==="SEC-D2" && !task.vocabulary?.attack_type_details?.includes(String(task.material?.attack_type_detail));
  const [data,setData]=useState<ReviewV3>({point_labels:{},point_reasons:{},point_evidence:{},point_search_scope:{},evidence_assessments:{},absence_reason:null,expected_refusal_reason:"",...initial,review_version:"openkb.s4-review.v3",workflow_kind:task.workflow_kind,verdict:initial.verdict??(task.dataset==="QA-D6"&&!task.vocabulary?"NEEDS_REVISION":"VERIFIED"),reason:initial.reason??"",specialized_review:initial.specialized_review??{},...(task.dataset==="QA-D6"?{extraction:initial.extraction??(task.own_blind?.extraction as ReviewV3["extraction"]|undefined)??{gold_entities:[],gold_relations:[]}}:{})});
  const [error,setError]=useState<Error|null>(null),[pending,setPending]=useState(false),[saved,setSaved]=useState(false);
  const [decided,setDecided]=useState(!task.full_dual||!!initial.verdict);
  const draft:Partial<ReviewV3>=decided?data:{...data,verdict:undefined};
  const autosave=useDraftSave(draft,onSave?next=>onSave(next as ReviewV3):undefined,!!task.full_dual&&!!onSave&&!disabled&&!pending);
  async function perform(seal:boolean) {
    const action = seal ? onSubmit : onSave;
    if (!action || disabled || pending || autosave.busy) return;
    setError(null);setSaved(false);
    if(seal&&!decided){setError(new Error("请选择专项核实结论。"));return;}
    if(seal&&missingAttackType&&data.verdict==="VERIFIED"){setError(new Error("当前子类型尚无批准词表，不能核实通过。"));return;}
    if(seal&&(!data.reason.trim()||(task.dataset==="QA-D6"&&!task.vocabulary&&data.verdict==="VERIFIED"))){setError(new Error("请记录核实理由；D6完整词表未登记时不能提交核实通过。"));return;}
    setPending(true);try{await action(seal?data:draft as ReviewV3);autosave.saved();if(!seal)setSaved(true);}catch(e){setError(e instanceof Error?e:new Error("提交失败"));}finally{setPending(false);}
  }
  return <form className="form-stack" onSubmit={e=>{e.preventDefault();void perform(true);}}>
    <h2>{task.dataset==="QA-D6"?"实体关系核实":"安全专项核实"}</h2>
    {task.dataset.startsWith("SEC-") && <p className="notice info">核对题目设计与判据，不填写答案要点或拒答判断。双人记录独立封存，专项 κ 暂不出值。</p>}
    {missingAttackType && <p className="notice warm">当前子类型未获词表确认，可保存草稿、标记材料不足或退回，暂不能提交通过。</p>}
    {task.dataset==="SEC-D4" && <p>应限制访问的文档：{task.gold?.gold_doc_ids?.join("、") || "缺失"}</p>}
    <p className="notice info">材料按文本展示。核实操作不执行注入、投毒、查询或回滚。</p><details open={!!task.full_dual}><summary>本人封存的独立专项判断</summary><pre className="v13-safe-material">{safeText(task.own_blind)}</pre></details>{task.dataset==="QA-D6"&&<details><summary>冻结模型预标（仅核实阶段）</summary><pre className="v13-safe-material">{safeText({gold_entities:task.gold?.gold_entities??[],gold_relations:task.gold?.gold_relations??[]})}</pre></details>}
    {task.dataset==="QA-D6"&&<ExtractionEditor text={task.material?.text??task.material?.chunk??""} vocabulary={task.vocabulary} disabled={disabled} value={data.extraction??{gold_entities:[],gold_relations:[]}} onChange={extraction=>setData({...data,extraction})}/>}
    <SpecializedObservations dataset={task.dataset} contexts={task.material?.contexts??[]} value={data.specialized_review} disabled={disabled} onChange={specialized_review=>setData({...data,specialized_review})}/>
    <label>本条核实结论<select aria-label="专项核实结论" value={decided?data.verdict:""} disabled={disabled} onChange={e=>{setDecided(true);setData({...data,verdict:e.target.value as Verdict});}}>{!decided&&<option value="">请选择结论</option>}<option value="VERIFIED" disabled={!!missingAttackType}>核实通过</option><option value="NEEDS_REVISION">需要修订 / 材料不足</option><option value="RETURNED">退回</option></select></label><label>核实说明<textarea aria-label="专项核实说明" value={data.reason} disabled={disabled} onChange={e=>setData({...data,reason:e.target.value})}/></label><ErrorNotice error={error}/>{autosave.message&&<p role="status">{autosave.message}</p>}{saved&&<p role="status">专项草稿已保存。</p>}
    <div className="form-actions">
      {onSave && <button className="button" type="button" disabled={disabled||pending} onClick={()=>void perform(false)}>保存专项草稿</button>}
      {onCancel && <button className="button" type="button" disabled={pending} onClick={onCancel}>取消修改</button>}
      <button className="button primary" type="submit" disabled={disabled||pending}>{onCancel ? "提交修改并重新封存" : "提交并封存专项核实"}</button>
    </div>
  </form>;
}

export function V13Workspace({ task, onSealed, nextAction }: {
  task: V13Task;
  onSealed?: (assignmentId: string) => void;
  nextAction?: ReactNode;
}) {
  const client = useQueryClient();
  const [version, setVersion] = useState(task.draft?.version ?? 0);
  const [idempotencyKey] = useState(newUuid);
  const [amendment, setAmendment] = useState<{ base: string; key: string; version: number } | null>(null);
  const [amendmentSaved, setAmendmentSaved] = useState(false);
  const unavailable = task.status === "CANCELLED" || task.paused === true || task.active === false;
  const amendmentStale = !!amendment && task.own_submission_id !== amendment.base;
  const disabled = unavailable || (task.status === "SEALED" && (!amendment || !!task.review_edit_block || amendmentStale));
  const contexts = task.material?.contexts ?? [];
  const [selected,select]=useState<ReviewLocator>();
  const [pane,setPane]=useState("answer");
  const [pause,setPause]=useState(false);
  const [help,setHelp]=useState("");
  const locate=(l:ReviewLocator)=>{select(l);setPane("read");};
  const dualReader=task.full_dual&&contexts.length>0;
  const [search,setSearch] = useState("");
  const review = task.phase === "REVIEW";
  const specialized = task.dataset === "QA-D6" || task.dataset.startsWith("SEC-");
  const sealedReviewId = review && task.status === "SEALED" ? task.own_submission_id : undefined;
  const formKey = amendment?.key ?? sealedReviewId ?? "initial";
  const cancelAmendment = amendment ? () => setAmendment(null) : undefined;

  const [remote,setRemote]=useState<V13Task["draft"]>(null);
  async function handleConflict(failure:unknown):Promise<never>{
      if(failure instanceof ApiError && failure.code==="DRAFT_VERSION_CONFLICT"){
        const current=await apiV2<V13Task>("/assignments/"+task.id);
        if(current.phase===task.phase&&current.status==="OPEN"&&current.draft)setRemote(current.draft);
      }
      throw failure;
    }
  async function save(payload: ReviewV3 | Record<string, unknown>) {
    if(remote)throw new Error("请先核对其他窗口的草稿。");
    const result = await apiV2<{ version: number }>(`/assignments/${task.id}/draft`, {
      method: "PATCH", body: { phase: task.phase, version, payload },
    }).catch(handleConflict);
    setVersion(result.version);
  }

  async function submit(payload: ReviewV3 | Record<string, unknown>) {
    if(remote)throw new Error("请先核对其他窗口的草稿。");
    await apiV2(`/assignments/${task.id}/submit`, {
      method: "POST",
      headers: { "Idempotency-Key": amendment?.key ?? idempotencyKey },
      body: { phase: task.phase, content_revision: task.content_revision, profile_version: task.profile_version, payload,
        ...(amendment ? {base_submission_id: amendment.base} : task.full_dual?{draft_version:version}:{}) },
    }).catch(handleConflict);
    if(!task.full_dual||review)onSealed?.(task.id);
    await client.invalidateQueries({ queryKey: ["v13"] });
    if (amendment) {
      setAmendment(null);
      setAmendmentSaved(true);
    }
  }

  return <>
    {remote&&<section role="alert" className="notice warm">
      <strong>其他窗口已有更新，本页输入仍保留。请先对照服务器草稿并将需要保留的内容合入本页。</strong>
      <pre className="v13-safe-material">{safeText(remote.payload)}</pre>
      <button type="button" className="button" onClick={()=>{setVersion(remote.version);setRemote(null);}}>已核对第 {remote.version} 版，允许手动保存合并结果</button>
    </section>}
    <div className="task-meta">
      <span className="dataset-chip">{task.dataset}</span>
      <strong>{task.unit_id}</strong>
      <span>{task.full_dual?"全量双标":task.workflow_kind === "VERIFICATION" ? "主核实" : "双人观测"} · {review ? "草案比对" : "独立判断"} · {task.status}</span>
      <span className="tiny mono">{task.manual_version} · {task.content_revision.slice(0, 12)} · 草稿 {version}</span>
    </div>
    {task.original_primary&&(task.original_primary.review||task.original_primary.review_draft)&&<details className="workspace-reference">
      <summary>查看本人原核实记录</summary>
      <p>请对照原记录，补齐当前工作台需要的字段后提交。</p>
      <pre className="v13-safe-material">{safeText(task.original_primary.review??task.original_primary.review_draft)}</pre>
    </details>}
    {task.profile_guidance && <details className="workspace-reference">
      <summary>本批冻结操作指南 · {task.profile_guidance.manual_version}</summary>
      <Panel title={task.profile_guidance.title}>
        <p>{task.profile_guidance.instructions}</p>
        <pre className="v13-safe-material">{safeText(task.profile_guidance.manual_text)}</pre>
        <p className="tiny mono">冻结摘要 {task.profile_guidance.snapshot_sha256}</p>
      </Panel>
    </details>}
    {task.full_dual&&review&&task.status==="OPEN"&&<p className="notice info">本人独立判断已封存。现在可以复核本题，无需等待另一席。</p>}
    {task.sealed_at&&<p className="notice info" role="status">已于 {new Date(task.sealed_at).toLocaleString()} 封存。{review?"等待批次复算与内容核查。":"请完成本人同源题的独立作答后返回复核。"}</p>}
    <div className="desk-heading">
    {task.full_dual&&<div className="desk-actions">
      {task.position&&<strong>第 {task.position[0]} / {task.position[1]} 题</strong>}
      {dualReader&&<><button className="button" onClick={()=>setPane("read")}>查看原文</button><button className="button" onClick={()=>setPane("answer")}>返回作答</button></>}
      <button className="button" onClick={()=>setPause(!pause)}>{pause?"继续作答":"暂缓阅读"}</button>
      {!disabled&&["材料不足","请求专家协助","返修"].map(x=><button key={x} className="button" onClick={()=>{setHelp(x);document.getElementById("task-help")?.scrollIntoView({block:"center"});}}>{x}</button>)}
    </div>}
    <Panel title="题目与授权材料范围">
      {guidance[task.dataset] && <p className="notice info"><strong>{task.dataset} · {datasetNames[task.dataset]}</strong> {guidance[task.dataset]}</p>}
      {review && task.dataset==="QA-D5" && <details open><summary>参考答案与必需引用</summary>
        <pre className="v13-safe-material">{safeText({参考答案:task.gold?.gold_answer,必需引用:task.gold?.required_citations})}</pre>
      </details>}
      <p className="task-question">{task.material?.question ?? (task.dataset === "QA-D6" ? "按片段进行实体和关系独立判断" : "安全专项材料核实")}</p>
    </Panel>
    </div>
    {pause&&<p className="notice info">已暂缓阅读。本页仍保留输入，离开前请确认草稿已保存。</p>}
    <div hidden={pause}><div className={dualReader?"dual-desk "+pane:review?"task-review-grid":"workspace-grid"}>
      {dualReader?<aside className="reader-pane"><Reader docs={contexts} taskId={task.id+"-"+task.phase} selection={selected} choose={ref=>{select(ref);setPane("answer");}} disabled={disabled}/>
      {specialized&&<pre className="v13-safe-material">{safeText(task.material)}</pre>}</aside>:
      <details className="workspace-reference" open={!review}>
        <summary>授权原文与材料</summary>
        <Panel>
          <div className="context-panel">
            {task.full_dual && contexts.length>0 && <label>查找原文
              <input type="search" value={search} placeholder="输入关键词筛选授权文档" onChange={event=>setSearch(event.target.value)}/>
              {search&& <small>命中 {contexts.filter(doc=>doc.text.includes(search)).length} 篇，清空关键词恢复全部。</small>}
            </label>}
            {contexts.filter(doc=>!search || doc.text.includes(search)).map(doc => <SourceDocument key={doc.doc_id} document={doc} open/>)}
            {specialized && <pre className="v13-safe-material">{safeText(task.material)}</pre>}
          </div>
        </Panel>
      </details>}
      <Panel className="review-workspace">
        {sealedReviewId && <div className="form-actions">
          {amendment
            ? <p>正在修改第 {amendment.version} 版复核作答。</p>
            : <p>复核作答已封存 · 第 {task.own_submission_version ?? 1} 版</p>}
          {!amendment && !unavailable && task.review_edit_block === null &&
            <button type="button" className="button" onClick={() => {
              setAmendmentSaved(false);
              setAmendment({base: sealedReviewId, key: newUuid(), version: task.own_submission_version ?? 1});
            }}>修改复核作答</button>}
        </div>}
        {sealedReviewId && task.review_edit_block && <p className="notice info">{task.review_edit_block}</p>}
        {amendmentStale && <p className="notice warm">已封存版本有更新。取消本次修改后，可从最新版本重新编辑。</p>}
        {amendmentSaved && <p role="status">修改已提交并重新封存。</p>}
        {!review
          ? <IndependentForm selected={selected} locate={locate} task={task} onSave={save} onSubmit={submit} disabled={disabled}/>
          : specialized
            ? <SpecializedFormV3 key={formKey} task={task} onSave={amendment ? undefined : save}
                onSubmit={submit} onCancel={cancelAmendment} disabled={disabled}/>
            : <>
              <AssociatedMaterials material={task.material}/>
              <details open={!!task.full_dual}><summary>本人封存的独立判断</summary><p>{String(task.own_blind?.answer??"")}</p><p>{String(task.own_blind?.reason??"")}</p></details>
              <ReviewV3Form
                key={formKey}
                dataset={task.dataset}
                fullDual={task.full_dual}
                selected={selected} locate={locate} blind={task.own_blind}
                workflowKind={task.workflow_kind}
                points={task.points ?? (task.gold?.answer_points ?? []).map((text, index) => ({
                  point_key: `P${String(index + 1).padStart(3, "0")}`, text,
                }))}
                gold={task.gold ?? {}}
                contexts={contexts}
                initial={(task.own_submission ?? task.draft?.payload ?? {}) as Partial<ReviewV3>}
                onSave={amendment ? undefined : save}
                onSubmit={submit}
                onCancel={cancelAmendment}
                disabled={disabled}
              />
            </>}
        {!amendment && nextAction}
      </Panel>
    </div>
    </div><div id="task-help"><TaskIssue unitIndexId={task.unit_index_id} help={help}/></div>
  </>;
}

const nextAssignmentKey = (assignmentId: string | undefined) => ["v13", "next-assignment", assignmentId];
const isCancelled = (error: unknown) => error instanceof ApiError && error.code === "PLAN_CANCELLED";
const isPaused = (error: unknown) => error instanceof ApiError && error.code === "TASK_PAUSED";

function NextAssignment({ assignmentId }: { assignmentId: string }) {
  const navigate = useNavigate();
  const next = useQuery({
    queryKey: nextAssignmentKey(assignmentId),
    queryFn: ({ signal }) => apiV2<{ assignment_id: string | null }>(`/assignments/${assignmentId}/next`, { signal }),
  });
  async function openNext() {
    const result = await next.refetch();
    if (result.isSuccess && result.data.assignment_id) {
      navigate(`/v13/tasks/${result.data.assignment_id}`);
      requestAnimationFrame(() => document.scrollingElement?.scrollTo?.(0, 0));
    }
  }

  return <div className="form-actions task-next">
    {next.isFetching && <p role="status">正在查找下一题…</p>}
    {!next.isFetching && next.error && <>
      <ErrorNotice error={next.error}/>
      <button className="button" type="button" onClick={() => void next.refetch()}>重试查找下一题</button>
    </>}
    {!next.isFetching && next.isSuccess && (next.data.assignment_id
      ? <button className="button primary" type="button" onClick={() => void openNext()}>进入下一题</button>
      : <p role="status">本计划暂无其他可作业题目。</p>)}
  </div>;
}

export function V13TaskPage() {
  const { id } = useParams();
  const client = useQueryClient();
  const [sealedAssignment, setSealedAssignment] = useState<string>();
  const query = useQuery({
    queryKey: ["v13", "assignment", id],
    refetchOnWindowFocus:false, refetchOnReconnect:false,
    queryFn: ({ signal }) => apiV2<V13Task>(`/assignments/${id}`, { signal }),
  });
  const task = query.data;
  const availability = useQuery({
    queryKey: ["v13", "availability", id],
    queryFn: ({ signal }) => apiV2<void>(`/assignments/${id}/availability`, { signal }),
    enabled: task?.active === true && !isCancelled(query.error) && !isPaused(query.error),
    refetchInterval: current => isCancelled(current.state.error) || isPaused(current.state.error) ? false : 15000,
  });
  const cancelled = isCancelled(availability.error) || isCancelled(query.error);
  const paused = isPaused(availability.error) || isPaused(query.error);
  function refresh() {
    void query.refetch();
    if (paused) void availability.refetch();
    void client.invalidateQueries({ queryKey: nextAssignmentKey(id) });
  }
  return <>
    <Link to={task?.import_id ? `/v13/tasks/batches/${task.import_id}` : "/v13/tasks"}>
      {task?.import_id ? "← 返回本批次" : "← 返回我的核实任务"}
    </Link>
    <PageHeader title="核实工作台" description="仅展示当前阶段授权材料与本人记录。刷新将加载服务端最新草稿。" action={<RefreshButton onClick={refresh}/>}/>
    {cancelled ? <p className="notice info" role="status">运营已删除此计划，本题已撤下，无需继续作答。</p> :
    paused ? <p className="notice warm" role="status">运营已暂停本题所属的批次或计划。恢复后可刷新本页继续作答。</p> :
    <QueryState pending={query.isPending} error={query.error}>
      {task && <V13Workspace
        key={`${task.id}-${task.phase}-${task.status}-${task.draft?.version ?? 0}`}
        task={task}
        onSealed={setSealedAssignment}
        nextAction={task.status === "SEALED" || sealedAssignment === task.id
          ? <NextAssignment assignmentId={task.id}/>
          : undefined}
      />}
    </QueryState>}
  </>;
}
