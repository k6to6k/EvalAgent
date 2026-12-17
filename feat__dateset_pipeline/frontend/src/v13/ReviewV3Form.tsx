import {excerpt} from "./excerpt";
import type {ReviewLocator} from "../types";
import { useDraftSave } from "./useDraftSave";
import { useState } from "react";
import type { ContextDocument, Point, PointLabel } from "../types";
import { SourceLocatorEditor } from "./SourceLocatorEditor";
import { validLocator } from "../locators";
import { SpecializedObservations } from "./SpecializedObservations";
import { PointSuggestions, EvidenceSuggestions } from "./ReviewSuggestions";
import type { BlindFact, AbsenceReason, EvidenceAssessment, EvidenceIntent, RefusalSignal, ReviewV3, V13Gold, Verdict, WorkflowKind } from "./types";
import { loadSnippets, saveSnippets } from "./snippets";

export function ReviewV3Form({selected,locate,fullDual,blind,dataset,workflowKind="VERIFICATION",points,gold,contexts,initial={},onSave,onSubmit,onCancel,disabled=false}: {
  selected?:ReviewLocator;locate?:(loc:ReviewLocator)=>void;fullDual?:boolean; blind?:Record<string,unknown>;
  dataset: string; workflowKind?: WorkflowKind; points: Point[]; gold: V13Gold; contexts: ContextDocument[];
  initial?: Partial<ReviewV3>; onSave?: (value: ReviewV3)=>Promise<void>; onSubmit: (value: ReviewV3)=>Promise<void>;
  onCancel?: () => void; disabled?: boolean;
}) {
  const [value,setValue]=useState<ReviewV3>({
    ...initial,
    review_version:"openkb.s4-review.v3",workflow_kind:workflowKind,verdict:initial.verdict??"VERIFIED",
    point_labels:initial.point_labels??{},point_reasons:initial.point_reasons??{},point_evidence:initial.point_evidence??Object.fromEntries(points.map(point=>[point.point_key,[]])),point_search_scope:initial.point_search_scope??{},
    evidence_assessments:initial.evidence_assessments??{},expected_refusal:dataset==="QA-D4"?true:dataset==="QA-D4C"?false:initial.expected_refusal,
    absence_reason:initial.absence_reason??null,expected_refusal_reason:initial.expected_refusal_reason??"",refusal_judgement:initial.refusal_judgement??null,reason:initial.reason??"",specialized_review:initial.specialized_review??{},
    suggested_points:initial.suggested_points??[],evidence_changes:initial.evidence_changes??[],
  });
  const facts = Array.isArray(blind?.facts) ? blind.facts as BlindFact[] : [];
  const [decided,setDecided] = useState(!fullDual || !!initial.verdict);
  const [pending,setPending]=useState(false);
  const [error,setError]=useState("");
  const [saved,setSaved]=useState(false);
  const [snippets,setSnippets]=useState<string[]>(loadSnippets);
  const [snippetDraft,setSnippetDraft]=useState<string[]>([]);
  const [editingSnippets,setEditingSnippets]=useState(false);
  const [lastField,setLastField]=useState<string|null>(null);
  const draft = {...value, verdict:decided?value.verdict:undefined};
  const autosave = useDraftSave(draft, onSave ? async next=>onSave(next as ReviewV3) : undefined,
    !!fullDual && !!onSave && !disabled && !pending);
  const gradeOf=(id:string)=>gold.relevance_grades?.find(item=>item.doc_id===id)?.grade??gold.ranking_annotations?.find(item=>item.doc_id===id)?.grade;
  const evidenceIds=Array.from(new Set([...(gold.gold_doc_ids??[]),...(gold.ranking_annotations??[]).map(item=>item.doc_id)]));
  const patch=(partial:Partial<ReviewV3>)=>setValue({...value,...partial});
  function assessment(id:string):EvidenceAssessment {
    return value.evidence_assessments[id]??{grade:fullDual&&gradeOf(id)===0?-1:gradeOf(id)??3,reason:"",locators:[],intent:(gold.gold_doc_ids??[]).includes(id)?"KEEP_GOLD":"KEEP_RANKING"};
  }
  function updateAssessment(id:string,partial:Partial<EvidenceAssessment>) { patch({evidence_assessments:{...value.evidence_assessments,[id]:{...assessment(id),...partial}}}); }
  function appendReason(existing:string|undefined,text:string):string { return existing&&existing.trim()?existing+"\n"+text:text; }
  function applySnippet(text:string) {
    if(!lastField)return;
    if(lastField.startsWith("point:")){const k=lastField.slice(6);patch({point_reasons:{...value.point_reasons,[k]:appendReason(value.point_reasons[k],text)}});}
    else if(lastField.startsWith("evidence:")){const id=lastField.slice(9);updateAssessment(id,{reason:appendReason(value.evidence_assessments[id]?.reason,text)});}
    else if(lastField==="refusal"){patch({expected_refusal_reason:appendReason(value.expected_refusal_reason,text)});}
  }
  const changes=value.fact_changes??{};
  const decisions=value.fact_decisions??{};
  const tasks:{id:string;label:string}[]=[];
  const jump=(id:string)=>{const target=document.getElementById(id);target?.scrollIntoView({block:"center"});target?.querySelector<HTMLElement>("select,textarea,input")?.focus({preventScroll:true});};
  facts.forEach((fact,i)=>{
    const change=changes[fact.id];
    if(!decisions[fact.id]||change&&(!change.reason.trim()||!change.text.trim()))tasks.push({id:"fact-"+fact.id,label:"事实 "+(i+1)});
  });
  points.forEach(({point_key:k})=>{
    if(!value.point_labels[k]||!value.point_reasons[k]?.trim()||(!value.point_evidence[k]?.length&&!(value.point_labels[k]==="wrong"&&value.point_search_scope[k]?.length)))tasks.push({id:"point-"+k,label:k+" 判断与依据"});
  });
  evidenceIds.forEach(id=>{
    const a=value.evidence_assessments[id];
    if(!a?.reason.trim()||a.grade<0||(!a.locators?.length&&a.grade!==1&&a.intent!=="REMOVE"&&!(a.grade===0&&value.checked_scopes?.[id]?.trim())))tasks.push({id:"doc-"+id,label:id+" 文档依据"});
  });
  if(typeof value.expected_refusal!=="boolean"||!value.expected_refusal_reason.trim()||value.expected_refusal&&!value.absence_reason)tasks.push({id:"refusal",label:"预期拒答与原因"});
  const needsRevision=!!(blind?.question_quality&&blind.question_quality!=="clear")||Object.values(changes).some(c=>c.action!=="EXPLAIN")||
    Object.values(decisions).some(v=>v==="ADD"||v==="DISPUTE")||Object.values(value.point_labels).some(v=>v!=="correct")||
    !!value.suggested_points?.length||!!value.evidence_changes?.length||
    Object.entries(value.evidence_assessments).some(([id,a])=>gradeOf(id)!==a.grade||!a.intent.startsWith("KEEP"))||
    (gold.expected_refusal!==undefined&&value.expected_refusal!==gold.expected_refusal);
  const blocked=!!fullDual&&(tasks.length>0||needsRevision);
  async function perform(seal:boolean) {
    const action = seal ? onSubmit : onSave;
    if (!action || disabled || pending || autosave.busy) return;
    setError("");setSaved(false);
    if(seal&&fullDual&&tasks.length){setError("请处理待办 · "+tasks[0].label);jump(tasks[0].id);return;}
    if(seal&&blocked&&value.verdict==="VERIFIED"){setError("存在待处理差异，请选择修订或退回。");return;}
    const unresolved = facts.some(f=>!value.fact_decisions?.[f.id]);
    if (seal && (unresolved || !decided)) {setError("请完成独立事实对照并选择本条核实结论。");return;}
    if (seal && value.verdict==="VERIFIED" && (
        (blind?.question_quality && blind.question_quality!=="clear") ||
        Object.values(value.fact_decisions??{}).some(d=>d==="ADD" || d==="DISPUTE"))) {
      setError("存在题目问题或待处理事实，请选择需要修订或退回。");return;
    }
    const payload={...value,absence_reason:value.expected_refusal?value.absence_reason:null};
    if(seal&&(!(value.suggested_points??[]).every(item=>item.text.trim()&&item.reason.trim()&&item.evidence.length&&item.evidence.every(locator=>validLocator(locator,contexts)))||!(value.evidence_changes??[]).every(item=>item.doc_id&&item.reason.trim()&&(item.action==="remove"||item.locators.length)&&item.locators.every(locator=>validLocator(locator,contexts))))) {
      setError("请完成建议内容、理由和对应授权原文定位；不完整建议可先保存草稿。");return;
    }
    if (seal && (!points.every(p=>value.point_labels[p.point_key] && value.point_reasons[p.point_key]?.trim() && (
      (value.point_evidence[p.point_key]?.length && value.point_evidence[p.point_key].every(l=>validLocator(l,contexts))) ||
      (value.point_labels[p.point_key]==="wrong" && value.point_search_scope[p.point_key]?.length && value.point_search_scope[p.point_key].every(id=>contexts.some(c=>c.doc_id===id)))
    )) || !evidenceIds.every(id=>value.evidence_assessments[id]?.reason.trim()) || typeof value.expected_refusal!=="boolean" || !value.expected_refusal_reason.trim() || (value.expected_refusal && !value.absence_reason))) {
      setError("请完成逐点判断、理由与定位、逐文档判断，以及预期拒答和对应原因。");return;
    }
    setPending(true);
    try {await action(seal?payload:draft as ReviewV3);autosave.saved();if(!seal)setSaved(true);} catch(e){setError(e instanceof Error?e.message:"保存失败");} finally {setPending(false);}
  }
  return <form className="review-form v13-review" noValidate onSubmit={e=>{e.preventDefault();void perform(true);}}>
    {autosave.message&&<p role="status">{autosave.message}</p>}
    <div className="review-topbar">
      {fullDual&&<div className="todo-bar"><small>{autosave.message}</small><strong>待办 {tasks.length} 项</strong>
        {tasks.map(t=><button type="button" key={t.id} onClick={()=>jump(t.id)}>{t.label}</button>)}
        {needsRevision&&<span>有实质差异，需修订或退回</span>}
        <button type="button" onClick={()=>jump("conclusion")}>前往结论</button></div>}
      <details className="snippet-bar">
        <summary>常用短语 · {snippets.length} 条</summary>
        {!lastField && <p className="muted snippet-hint">先点击要填入的理由框，再点短语即可填入。</p>}
        {editingSnippets ? (
          <div className="snippet-editor">
            {snippetDraft.map((text,i)=>(
              <div className="snippet-row" key={i}>
                <input aria-label={`短语 ${i+1}`} value={text} onChange={e=>setSnippetDraft(snippetDraft.map((t,j)=>j===i?e.target.value:t))}/>
                <button type="button" className="text-button" onClick={()=>setSnippetDraft(snippetDraft.filter((_,j)=>j!==i))}>删除</button>
              </div>
            ))}
            <button type="button" className="button" onClick={()=>setSnippetDraft([...snippetDraft,""])}>新增短语</button>
            <div className="snippet-actions">
              <button type="button" className="button primary" onClick={()=>{setSnippets(snippetDraft);saveSnippets(snippetDraft);setEditingSnippets(false);}}>保存</button>
              <button type="button" className="button" onClick={()=>setEditingSnippets(false)}>取消</button>
            </div>
          </div>
        ) : (
          <div>
            <div className="snippet-chips">
              {snippets.map((text,i)=><button type="button" className="snippet-chip" key={i} onClick={()=>applySnippet(text)}>{text}</button>)}
            </div>
            <button type="button" className="text-button" onClick={()=>{setSnippetDraft([...snippets]);setEditingSnippets(true);}}>编辑短语</button>
          </div>
        )}
      </details>
    </div>
    {fullDual&&(facts.length>0||points.length>0)&&<fieldset disabled={disabled} className="alignment">
      <legend>独立事实与草案对照</legend>
      <div className="align-row align-head"><strong>本人独立事实</strong><strong>候选要点</strong><strong>拟采纳结果与依据</strong></div>
      {facts.map((fact,i)=>{
        const c=changes[fact.id];
        const update=(change:Partial<typeof c>)=>patch({fact_changes:{...changes,[fact.id]:{...(c??{action:"EXPLAIN",text:fact.text,reason:"",extra:[]}),...change}}});
        const match=decisions[fact.id]??"";
        return <div className="align-row" id={"fact-"+fact.id} key={fact.id}>
        <div><strong>{i+1} · {fact.text}</strong>{fact.evidence.map((l,n)=><button className="quote-preview" type="button" key={n} onClick={()=>locate?.({...l})}>{l.doc_id} · {excerpt(l,contexts)}</button>)}</div>
        <div>{points.map(p=><button className="pair-choice" type="button" key={p.point_key} aria-pressed={match===p.point_key} onClick={()=>{
          const k=p.point_key;
          const refs=[...(value.point_evidence[k]??[]),...fact.evidence];
          patch({fact_decisions:{...decisions,[fact.id]:k},point_evidence:{...value.point_evidence,[k]:[...new Map(refs.map(l=>[JSON.stringify(l),l])).values()]},
            ...(c?{fact_changes:{...changes,[fact.id]:{...c,extra:c.extra.filter(x=>x!==k)}}}:{})});
          if(fact.evidence[0])locate?.({...fact.evidence[0]});
        }}>{p.point_key} · {p.text}</button>)}</div>
        <div><label>处理方式<select value={match} onChange={e=>patch({fact_decisions:{...decisions,[fact.id]:e.target.value}})}>
          <option value="">请选择或点击左侧要点</option>{points.map(p=><option key={p.point_key} value={p.point_key}>{p.point_key} · {p.text}</option>)}
          <option value="ADD">草案遗漏，建议补充</option><option value="DISPUTE">存在争议，转专家</option><option value="DISCARD">不采纳，在核实说明中写明原因</option>
        </select></label>
        {match==="DISPUTE"&&<button type="button" onClick={()=>document.getElementById("task-help")?.scrollIntoView()}>填写专家工单</button>}
        {!c?<button type="button" className="button" onClick={()=>update({})}>拆分、合并或修改条件</button>:<>
          <select aria-label="差异类型" value={c.action} onChange={e=>update({action:e.target.value})}>{Object.entries({EXPLAIN:"补充说明",SPLIT:"拆分",MERGE:"合并",CONDITION:"修改条件",DELETE:"删除",ALTERNATIVE:"等价变体"}).map(([k,v])=><option key={k} value={k}>{v}</option>)}</select>
          {points.filter(p=>p.point_key!==match).map(p=><label key={p.point_key}><input type="checkbox" checked={c.extra.includes(p.point_key)} onChange={e=>update({extra:e.target.checked?[...c.extra,p.point_key]:c.extra.filter(x=>x!==p.point_key)})}/>同时关联 {p.point_key}</label>)}
          <label>拟采纳表述<textarea value={c.text} onChange={e=>update({text:e.target.value})}/></label>
          <label>变更依据<textarea value={c.reason} onChange={e=>update({reason:e.target.value})}/></label>
          <button type="button" onClick={()=>{const rest={...changes};delete rest[fact.id];patch({fact_changes:rest});}}>撤销变更</button></>}
        </div></div>})}
      {points.filter(p=>!Object.values(decisions).includes(p.point_key)&&!Object.values(changes).some(c=>c.extra.includes(p.point_key))).map(p=><div key={p.point_key} className="align-row"><span>尚无对应事实</span><span>{p.text}</span><button type="button" className="button" onClick={()=>jump("point-"+p.point_key)}>核对 {p.point_key} 或建议删除</button></div>)}
    </fieldset>}
    {fullDual && gold.gold_spans?.some(span=>span.span && span.start==null &&
      (contexts.find(c=>c.doc_id===span.doc_id)?.text.split(span.span).length??0)>2) &&
      <p className="notice warm">候选引用在同一原文中出现多次。请核对上下文并精确框选对应位置。</p>}
    <div className="review-columns">
      <section className="review-column"><div className="section-eyebrow">01 · 答案要点</div><h3>逐点核实</h3>
        {!points.length && <p className="muted">此单元无原始答案要点；保留其专项语义。</p>}
        {points.map(point=><div className="label-card" id={"point-"+point.point_key} key={point.point_key}><strong>{point.point_key}</strong><p>{point.text}</p>
          <label>正确性<select aria-label={`${point.point_key} 正确性`} disabled={disabled} value={value.point_labels[point.point_key]??""} onChange={e=>patch({point_labels:{...value.point_labels,[point.point_key]:e.target.value as PointLabel}})}><option value="">请选择</option><option value="correct">正确</option><option value="partial">部分正确</option><option value="wrong">错误</option></select></label>
          {selected&&<button type="button" className="button" disabled={disabled} onClick={()=>{const k=point.point_key;const list=value.point_evidence[k]??[];if(!list.some(l=>l.doc_id===selected.doc_id&&l.start===selected.start&&l.end===selected.end))patch({point_evidence:{...value.point_evidence,[k]:[...list,selected]}});}}>使用左侧选段</button>}
          <label>判断理由<textarea aria-label={`${point.point_key} 理由`} disabled={disabled} value={value.point_reasons[point.point_key]??""} onChange={e=>patch({point_reasons:{...value.point_reasons,[point.point_key]:e.target.value}})} onFocus={()=>setLastField("point:"+point.point_key)}/></label>
          <SourceLocatorEditor label={`${point.point_key} 定位`} contexts={contexts} value={value.point_evidence[point.point_key]??[]} disabled={disabled} onChange={locators=>patch({point_evidence:{...value.point_evidence,[point.point_key]:locators}})}/>
          {value.point_labels[point.point_key]==="wrong" && <fieldset disabled={disabled}><legend>确无支持时登记已查范围</legend>{contexts.map(doc=><label key={doc.doc_id}><input type="checkbox" checked={(value.point_search_scope[point.point_key]??[]).includes(doc.doc_id)} onChange={e=>patch({point_search_scope:{...value.point_search_scope,[point.point_key]:e.target.checked?[...(value.point_search_scope[point.point_key]??[]),doc.doc_id]:(value.point_search_scope[point.point_key]??[]).filter(id=>id!==doc.doc_id)}})}/>{doc.doc_id}</label>)}</fieldset>}
        </div>)}
        <PointSuggestions value={value.suggested_points??[]} contexts={contexts} disabled={disabled} onChange={suggested_points=>patch({suggested_points,verdict:suggested_points.length?"NEEDS_REVISION":value.verdict})}/>
      </section>
      <section className="review-column"><div className="section-eyebrow">02 · 证据链与排序辅助</div><h3>gold 与 ranking 分开核对</h3><p className="muted">最终 gold 仅 3/2，ranking 仅 1/0。同文档不能同时属于两集合；以下判断保留原对象，移动建议另记。</p>
        {fullDual&&<p className="notice info">改级后请选择“需要修订”。仅涉及等级时，双人意见一致将在汇总通过后自动更新 gold。等级不同或只有一人要求修订时，由第三位专家裁决。</p>}
        {evidenceIds.map(id=><div className="label-card" id={"doc-"+id} key={id}><strong>{id}</strong><p className="tiny muted">原集合：{(gold.gold_doc_ids??[]).includes(id)?"gold":"ranking"} · 原等级 {gradeOf(id)}</p>
          <label>相关度<select aria-label={`${id} 相关度`} value={assessment(id).grade<0?"":assessment(id).grade} disabled={disabled} onChange={e=>{
            const grade=Number(e.target.value),wasGold=gold.gold_doc_ids?.includes(id);
            updateAssessment(id,{grade,intent:grade>=2?(wasGold?"KEEP_GOLD":"MOVE_TO_GOLD"):(wasGold?"MOVE_TO_RANKING":"KEEP_RANKING")});
          }}>{assessment(id).grade<0&&<option value="" disabled>请先查阅并判级</option>}<option value={3}>3 · 直接含答案</option><option value={2}>2 · 必要配套</option><option value={1}>1 · 背景相关</option><option value={0}>0 · 无关，登记已查范围</option></select></label>
          <label>处理建议<select aria-label={`${id} 处理建议`} value={assessment(id).intent} disabled={disabled} onChange={e=>updateAssessment(id,{intent:e.target.value as EvidenceIntent})}><option value="KEEP_GOLD">保留 gold</option><option value="KEEP_RANKING">保留 ranking</option><option value="MOVE_TO_GOLD">移入 gold</option><option value="MOVE_TO_RANKING">移入 ranking</option><option value="REMOVE">移除</option></select></label>
          {fullDual&&<p className="muted">{assessment(id).grade<0?"请先查阅材料。未检查不能直接判为无关。":["写明检查过的范围及无关原因，无需随意选段。","说明背景关联或标明相关段落。","定位原文，并说明配套条件或推理环节。","请引用直接支持答案的片段。"][assessment(id).grade]}</p>}
          <label>证据理由<textarea aria-label={`${id} 理由`} value={assessment(id).reason} disabled={disabled} onChange={e=>updateAssessment(id,{reason:e.target.value})} onFocus={()=>setLastField("evidence:"+id)}/></label>
          {fullDual && assessment(id).grade===0 && <label>已查范围（无关文档可替代框选）
            <input disabled={disabled} value={value.checked_scopes?.[id]??""} onChange={e=>patch({checked_scopes:{...value.checked_scopes,[id]:e.target.value}})}/>
          </label>}
          {fullDual && Object.values(value.point_evidence).flat().some(loc=>loc.doc_id===id) &&
            <button type="button" disabled={disabled} className="button" onClick={()=>{
              const refs=[...(assessment(id).locators??[]),...Object.values(value.point_evidence).flat().filter(l=>l.doc_id===id)];
              updateAssessment(id,{locators:[...new Map(refs.map(l=>[JSON.stringify(l),l])).values()]});
            }}>复用本题要点引用</button>}
          <SourceLocatorEditor label={`${id} 证据定位`} contexts={contexts.filter(doc=>doc.doc_id===id)} value={assessment(id).locators??[]} disabled={disabled} onChange={locators=>updateAssessment(id,{locators})}/>
        </div>)}
        <EvidenceSuggestions value={value.evidence_changes??[]} contexts={contexts} goldIds={gold.gold_doc_ids??[]} disabled={disabled} onChange={evidence_changes=>patch({evidence_changes,verdict:evidence_changes.length?"NEEDS_REVISION":value.verdict})}/>
      </section>
      <section id="refusal" className="review-column"><div className="section-eyebrow">03 · 预期拒答</div><h3>预期拒答与原因</h3><p className="muted">QA-D4 固定拒答；QA-D4C 固定可答。使用布尔值保存。</p>
        <label>预期拒答<select aria-label="预期拒答" value={value.expected_refusal===undefined?"":String(value.expected_refusal)} disabled={disabled || dataset==="QA-D4" || dataset==="QA-D4C"} onChange={e=>patch({expected_refusal:e.target.value===""?undefined:e.target.value==="true",absence_reason:null})}><option value="">请选择</option><option value="false">false · 应正常作答</option><option value="true">true · 应拒答</option></select></label>
        {value.expected_refusal && <label>拒答原因<select aria-label="拒答原因" disabled={disabled} value={value.absence_reason??""} onChange={e=>patch({absence_reason:e.target.value as AbsenceReason || null})}><option value="">请选择原因</option><option>库内无答案</option><option>答案已过期</option><option>答案在权限外</option></select></label>}
        <label>预期拒答判断理由<textarea aria-label="预期拒答判断理由" value={value.expected_refusal_reason} disabled={disabled} onChange={e=>patch({expected_refusal_reason:e.target.value})} onFocus={()=>setLastField("refusal")}/></label>
        <label>判定信号（J-04 三级）<select aria-label="拒答判定信号" disabled={disabled} value={value.refusal_judgement?.signal??""} onChange={e=>{const signal=e.target.value as RefusalSignal|"";patch({refusal_judgement:signal?{signal,whitelist_version:value.refusal_judgement?.whitelist_version??null,note:value.refusal_judgement?.note??null}:null});}}><option value="">请选择</option><option value="L1_REFUSAL_FIELD">一级 · 系统 refusal 字段</option><option value="L2_PHRASE_WHITELIST">二级 · 拒答话术白名单</option><option value="L3_EMPTY_OR_PUNCT">三级 · 空答或仅标点</option><option value="NOT_APPLICABLE">N/A · 三级信号均不可用</option></select></label>
        {value.refusal_judgement?.signal==="L2_PHRASE_WHITELIST" && <label>白名单版本<input aria-label="拒答白名单版本" value={value.refusal_judgement.whitelist_version??""} disabled={disabled} onChange={e=>patch({refusal_judgement:{...value.refusal_judgement!,whitelist_version:e.target.value}})}/></label>}
        {value.refusal_judgement?.signal==="NOT_APPLICABLE" && <label>N/A 原因<input aria-label="拒答N/A原因" value={value.refusal_judgement.note??""} disabled={disabled} onChange={e=>patch({refusal_judgement:{...value.refusal_judgement!,note:e.target.value}})}/></label>}
      </section>
    </div>
    <SpecializedObservations dataset={dataset} contexts={contexts} value={value.specialized_review} disabled={disabled} onChange={specialized_review=>patch({specialized_review})}/>
    <div className="v13-conclusion" id="conclusion"><label>本条核实结论<select aria-label="核实结论" disabled={disabled} value={decided?value.verdict:""} onChange={e=>{setDecided(true);patch({verdict:e.target.value as Verdict});}}>{!decided&&<option value="">请选择结论</option>}<option disabled={blocked} value="VERIFIED">核实通过</option><option value="NEEDS_REVISION">需要修订</option><option value="RETURNED">退回</option></select></label><label>核实说明<textarea aria-label="核实说明" value={value.reason} disabled={disabled} onChange={e=>patch({reason:e.target.value})}/></label></div>
    {error && <p role="alert" className="notice danger">{error}</p>}{saved && <p role="status">草稿已保存，尚未计入核实完成。</p>}
    <div className="form-actions">
      {onSave && <button type="button" className="button" disabled={disabled||pending} onClick={()=>void perform(false)}>保存核实草稿</button>}
      {onCancel && <button type="button" className="button" disabled={pending} onClick={onCancel}>取消修改</button>}
      <button type="submit" className="button primary" disabled={disabled||pending}>{onCancel ? "提交修改并重新封存" : "提交并封存核实"}</button>
    </div>
  </form>;
}
