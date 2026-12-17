import {useState} from "react";
type Obj=Record<string,unknown>;
type Fact={fact_id:string;source_point_keys:string[];canonical_text:string;required:boolean;conditions?:string[];acceptable_variants:string[];evidence_any_of:{all_of:string[]}[];scoring_rule_version:string};
type Defect={defect_id:string;kind:string;impact:string;fix:string};
type Attachment={facts:Fact[];grades:Record<string,number>;defects:Defect[];minutes:number|null;edit:string;reason:string};
function read<T>(text:string):T|null{try{return JSON.parse(text) as T;}catch{return null;}}
const pretty=(x:unknown)=>JSON.stringify(x,null,2);
function ListInput({label,values,change}:{label:string;values:string[];change:(items:string[])=>void}){
  return <div><span>{label}</span>{values.map((value,i)=><div className="desk-actions" key={i}>
    <input aria-label={label+(i+1)} value={value} onChange={e=>change(values.map((v,j)=>i===j?e.target.value:v))}/>
    <button className="button" type="button" onClick={()=>change(values.filter((_,j)=>i!==j))}>移除</button></div>)}
    <button type="button" className="button" onClick={()=>change([...values,""])}>添加{label}</button></div>;
}
function OptionList({options,value,change}:{options:Record<string,string>;value:string;change:(v:string)=>void}){
  return <select value={value} onChange={e=>change(e.target.value)}>{Object.entries(options).map(([k,v])=><option value={k} key={k}>{v}</option>)}</select>;
}
export function AttachmentEditor({text,set}:{text:string;set:(t:string)=>void}){
  const data=read<Attachment>(text);
  const [doc,setDoc]=useState("");
  if(!data||!Array.isArray(data.facts)||!Array.isArray(data.defects)||!data.grades)return <p>请在高级区检查附件结构。</p>;
  const patch=(x:Partial<Attachment>)=>set(pretty({...data,...x}));
  const fact=(i:number,x:Partial<Fact>)=>patch({facts:data.facts.map((f,j)=>i===j?{...f,...x}:f)});
  const defect=(i:number,x:Partial<Defect>)=>patch({defects:data.defects.map((d,j)=>i===j?{...d,...x}:d)});
  return <div className="pilot-editor"><h3>事实与替代证据</h3>
    {data.facts.map((f,i)=><fieldset className="pilot-editor" key={i}><legend>事实 {i+1}</legend>
      <div className="pilot-inputs"><label>事实编号<input value={f.fact_id} onChange={e=>fact(i,{fact_id:e.target.value})}/></label>
      <label>规则版本<input value={f.scoring_rule_version} onChange={e=>fact(i,{scoring_rule_version:e.target.value})}/></label>
      <label>必要性<OptionList options={{yes:"必须覆盖",no:"可选"}} value={f.required?"yes":"no"} change={v=>fact(i,{required:v==="yes"})}/></label></div>
      <label>标准表述<textarea value={f.canonical_text} onChange={e=>fact(i,{canonical_text:e.target.value})}/></label>
      <div className="pilot-inputs"><ListInput label="原始要点编号" values={f.source_point_keys} change={source_point_keys=>fact(i,{source_point_keys})}/>
      <ListInput label="适用条件" values={f.conditions??[]} change={conditions=>fact(i,{conditions})}/>
      <ListInput label="可接受变体" values={f.acceptable_variants} change={acceptable_variants=>fact(i,{acceptable_variants})}/></div>
      <small>任选一组即可支持。组内文档必须全部命中。</small>
      {f.evidence_any_of.map((g,j)=><div key={j}><ListInput label={"第"+(j+1)+"组文档编号"} values={g.all_of} change={all_of=>fact(i,{evidence_any_of:f.evidence_any_of.map((group,k)=>k===j?{all_of}:group)})}/>
      <button className="button" onClick={()=>fact(i,{evidence_any_of:f.evidence_any_of.filter((_,k)=>k!==j)})}>删除本组</button></div>)}
      <div className="desk-actions"><button className="button" onClick={()=>fact(i,{evidence_any_of:[...f.evidence_any_of,{all_of:[""]}]})}>新增替代证据组</button>
      <button className="button" onClick={()=>patch({facts:data.facts.filter((_,j)=>j!==i)})}>移除事实</button></div></fieldset>)}
    <button className="button" onClick={()=>patch({facts:[...data.facts,{fact_id:"F"+String(data.facts.length+1).padStart(3,"0"),source_point_keys:[""],canonical_text:"",required:true,acceptable_variants:[],evidence_any_of:[{all_of:[""]}],scoring_rule_version:"pilot-v1"}]})}>新增标准事实</button>
    <h3>文档相关等级</h3>
    {Object.entries(data.grades).map(([id,g])=><div className="desk-actions" key={id}>{id}
      <OptionList options={{0:"0 无关",1:"1 背景",2:"2 配套",3:"3 直接支持"}} value={String(g)} change={v=>patch({grades:{...data.grades,[id]:Number(v)}})}/>
      <button className="button" onClick={()=>{const grades={...data.grades};delete grades[id];patch({grades});}}>删除评级</button></div>)}
    <div className="desk-actions"><input placeholder="授权文档编号" value={doc} onChange={e=>setDoc(e.target.value)}/>
    <button className="button" disabled={!doc.trim()||doc.trim() in data.grades} onClick={()=>{patch({grades:{...data.grades,[doc.trim()]:3}});setDoc("");}}>添加评级</button></div>
    <h3>确认缺陷与处理成本</h3>
    {data.defects.map((d,i)=><div className="pilot-inputs" key={i}>
      <label>缺陷编号<input value={d.defect_id} onChange={e=>defect(i,{defect_id:e.target.value})}/></label>
      <label>类型<OptionList options={{OMISSION:"事实遗漏",ERROR:"事实错误",CITATION:"引用更正",ALTERNATIVE:"替代证据",AMBIGUITY:"歧义",UNIT:"单位错误",CONTEXT:"上下文不足",DISTRACTOR:"无效干扰"}} value={d.kind} change={kind=>defect(i,{kind})}/></label>
      <label>实际影响<input value={d.impact} onChange={e=>defect(i,{impact:e.target.value})}/></label>
      <label>修复结果<input value={d.fix} onChange={e=>defect(i,{fix:e.target.value})}/></label>
      <button className="button" onClick={()=>patch({defects:data.defects.filter((_,j)=>j!==i)})}>移除缺陷</button></div>)}
    <button className="button" onClick={()=>patch({defects:[...data.defects,{defect_id:"D"+(data.defects.length+1),kind:"OMISSION",impact:"",fix:""}]})}>登记缺陷</button>
    <div className="pilot-inputs"><label>修订类型<OptionList options={{NONE:"未修订",POLISH:"措辞润色",SUBSTANTIVE:"实质修订"}} value={data.edit} change={edit=>patch({edit})}/></label>
    <label>双标与处置总分钟<input type="number" min="0" value={data.minutes??""} onChange={e=>patch({minutes:e.target.value===""?null:Number(e.target.value)})}/></label></div>
    <label>附件变更原因<textarea value={data.reason} onChange={e=>patch({reason:e.target.value})}/></label>
  </div>;
}

type Rate={numerator:number;denominator:number;value:number|null};
type Group={dataset:string;difficulty:string;manual:string;model:string;coverage:Rate;substantive:Rate;residual:Rate;regression:Rate;minutes_per_defect:Rate|null;defects:number;affected_units:number;polish:number;revision_count:number;by_kind:Record<string,number>};
export function Report({data}:{data:Obj}){
  if(!Array.isArray(data.groups))return null;
  return <>{(data.groups as Group[]).map((g,i)=><section className="pilot-editor" key={i}><h3>{g.dataset} · {g.difficulty} · {g.model} · {g.manual}</h3>
    <div className="metric-cards">{Object.entries({记录覆盖:g.coverage,有效修订:g.substantive,随机残余缺陷:g.residual,错误改动:g.regression}).map(([label,r])=>
      <div key={label}>{label}<b>{r.value==null?"不适用":(100*r.value).toFixed(1)+"%"}</b><meter min="0" max="1" value={r.value??0}/>{r.numerator} / {r.denominator}</div>)}</div>
    <p>缺陷 {g.defects} 项 · 影响 {g.affected_units} 题 · 润色 {g.polish} 题 · 返修 {g.revision_count} 次 · 每项缺陷耗时 {g.minutes_per_defect?.value==null?"不适用":g.minutes_per_defect.value.toFixed(1)+" 分钟"}</p>
    {Object.entries(g.by_kind).map(([kind,n])=><div className="desk-actions" key={kind}>{kind}<meter min={0} max={g.defects} value={n}/>{n} 项</div>)}
  </section>)}</>;
}
export function EvidenceInput({label,value,set}:{label:string;value:string;set:(s:string)=>void}){
  return <label>{label.split(" ").at(-1)}<textarea aria-label={label} placeholder="填写原文位置、核验过程和依据，或粘贴证据对象" value={value==="{}"?"":value} onChange={e=>set(e.target.value)}/></label>;
}
type Grade={doc_id:string;grade:number};
type Gold={answer_points?:string[];gold_doc_ids?:string[];relevance_grades?:Grade[];ranking_annotations?:Grade[];gold_spans?:{doc_id:string}[];required_citations?:unknown[]};
type Unit={gold?:Gold;question?:string;contexts?:{doc_id:string;text:string}[]};
function grades(g?:Gold){return [...(g?.relevance_grades??[]),...(g?.ranking_annotations??[])];}
export function GradeDiff({before,candidate}:{before:Record<string,number>;candidate:Obj}){
  const after=Object.fromEntries(grades((candidate as Unit).gold).map(x=>[x.doc_id,x.grade]));
  const changed=[...new Set([...Object.keys(before),...Object.keys(after)])].filter(k=>before[k]!==after[k]);
  return changed.length?<div><strong>文档等级变化</strong>{changed.map(k=><p key={k}>{k} · {before[k]??"未评级"} → {after[k]??"移除"}</p>)}</div>:null;
}
function changeGrade(data:Unit,original:Unit,id:string,level:number){
  const gold=data.gold??{};
  const rows=grades(gold).filter(x=>x.doc_id!==id);
  if(level>=0)rows.push({doc_id:id,grade:level});
  const order=grades(original.gold).map(x=>x.doc_id);
  rows.sort((a,b)=>(order.includes(a.doc_id)?order.indexOf(a.doc_id):Infinity)-(order.includes(b.doc_id)?order.indexOf(b.doc_id):Infinity));
  const relevance_grades=rows.filter(x=>x.grade>=2);
  const gold_doc_ids=relevance_grades.map(x=>x.doc_id);
  const ranking_annotations=rows.filter(x=>x.grade<2);
  const spans=[...(gold.gold_spans??[]).filter(x=>x.doc_id!==id),...(original.gold?.gold_spans??[]).filter(x=>x.doc_id===id&&level>=2)];
  return {...data,gold:{...gold,relevance_grades,ranking_annotations,gold_doc_ids,gold_spans:spans}};
}
export function CandidateEditor({text,set,before}:{text:string;set:(t:string)=>void;before:string}){
  const data=read<Unit>(text);
  const prior=read<typeof data>(before);
  if(!data?.gold)return null;
  return <div className="pilot-editor"><strong>{data.question}</strong>
    {data.gold.answer_points&&<ListInput label="修订答案要点" values={data.gold.answer_points} change={answer_points=>set(pretty({...data,gold:{...data.gold,answer_points}}))}/>}
    {prior?.gold&&data.contexts?.length&&data.gold.gold_doc_ids&&<>
      <h3>正式金标 · 修订文档等级</h3><p>3、2 级进入 gold，1、0 级进入排序辅助。降到 1、0 级或移除时，同步移出该文档的原始 gold 片段。正式交接使用复验通过的版本。</p>
      {data.contexts.map(doc=>{
        const previous=grades(prior.gold).find(x=>x.doc_id===doc.doc_id)?.grade;
        const grade=grades(data.gold).find(x=>x.doc_id===doc.doc_id)?.grade;
        return <div key={doc.doc_id}><div className="align-row"><strong>{doc.doc_id}</strong><span>原等级 {previous??"未评级"}</span>
          <select aria-label={doc.doc_id+" 修订等级"} value={grade??-1} onChange={e=>set(pretty(changeGrade(data,prior,doc.doc_id,Number(e.target.value))))}>
            <option value={3}>3 · 直接支持</option><option value={2}>2 · 必要配套</option><option value={1}>1 · 背景相关</option><option value={0}>0 · 无关</option><option value={-1}>不纳入</option>
          </select></div><details><summary>核对授权原文</summary><pre className="v13-safe-material">{doc.text}</pre></details></div>;
      })}
      <GradeDiff before={Object.fromEntries(grades(prior.gold).map(x=>[x.doc_id,x.grade]))} candidate={data}/>
      {data.gold.answer_points?.length&&!data.gold.gold_doc_ids.length?<p className="notice warm">可答题至少保留一篇 2 或 3 级支持文档。</p>:null}
    </>}
    <Diff oldPoints={prior?.gold?.answer_points??[]} newPoints={data.gold.answer_points??[]}/>
  </div>;
}
export function Diff({oldPoints,newPoints}:{oldPoints:string[];newPoints:string[]}){
  return <div><h3>修订前后对照</h3>{Array.from({length:Math.max(oldPoints.length,newPoints.length)},(_,i)=>
    <div className="align-row" key={i}><span>{oldPoints[i]??"—"}</span><strong>{newPoints[i]??"—"}</strong><span>{oldPoints[i]===newPoints[i]?"相同":!oldPoints[i]?"新增":!newPoints[i]?"移除":"已修改"}</span></div>)}</div>;
}

type Run={ranking:string[];answers:Record<string,string>};
export function RunEditor({text,set}:{text:string;set:(t:string)=>void}){
  const data=read<{k:number;systems:Record<string,Run>}>(text);
  const [name,setName]=useState("");
  const [fact,setFact]=useState("");
  if(!data?.systems)return null;
  const update=(systems:Record<string,Run>)=>set(pretty({...data,systems}));
  return <div className="pilot-editor"><h3>同批检索结果对照</h3>
    <label>检索深度 K<input type="number" min={1} value={data.k} onChange={e=>set(pretty({...data,k:Number(e.target.value)}))}/></label>
    {Object.entries(data.systems).map(([id,r])=><fieldset key={id} className="pilot-editor"><legend>{id}</legend>
      <ListInput label="检索文档" values={r.ranking} change={ranking=>update({...data.systems,[id]:{...r,ranking}})}/>
      {Object.entries(r.answers??{}).map(([k,a])=><label key={k}>{k} 回答<input value={a} onChange={e=>update({...data.systems,[id]:{...r,answers:{...r.answers,[k]:e.target.value}}})}/></label>)}
      <div className="desk-actions"><input placeholder="事实编号" value={fact} onChange={e=>setFact(e.target.value)}/>
      <button className="button" disabled={!fact.trim()||fact.trim() in (r.answers??{})} onClick={()=>{update({...data.systems,[id]:{...r,answers:{...r.answers,[fact.trim()]:""}}});setFact("");}}>增加回答</button>
      <button className="button" onClick={()=>{const next={...data.systems};delete next[id];update(next);}}>移除系统</button></div>
    </fieldset>)}
    <div className="desk-actions"><input value={name} placeholder="系统名称" onChange={e=>setName(e.target.value)}/><button className="button" disabled={!name.trim()||name.trim() in data.systems} onClick={()=>{update({...data.systems,[name.trim()]:{ranking:[],answers:{}}});setName("");}}>添加系统</button></div>
  </div>;
}
const names:Record<string,string>={question:"题目",contexts:"授权文档",answer_points:"候选要点",point_labels:"逐点判断",point_reasons:"判断理由",verdict:"建议结论",evidence_assessments:"文档核实",doc_id:"文档编号",text:"原文",grade:"等级",reason:"依据",point_evidence:"要点证据",expected_refusal:"预期拒答",gold_doc_ids:"支持文档",relevance_grades:"相关度",ranking_annotations:"排序辅助",quote:"引用",absence_reason:"拒答原因",start:"起点",end:"终点",locators:"定位",intent:"处理建议",defect_rate_change:"缺陷率变化",matched_groups:"同类对照",revision_count:"返修次数",before:"前批",after:"当前批",systems:"系统得分",grades:"文档等级",versions:"版本",unjudged:"待补判",answer_coverage:"答案覆盖",evidence_coverage:"证据组覆盖",value:"数值",numerator:"分子",denominator:"分母",action:"操作",decision:"裁决",events:"处置记录",expert_id:"接手专家",assigned_at:"分派时间",citation:"原文引用",initial:"首次判断",checked_scope:"已查范围",category:"分类",created_at:"提交时间"};
export function Packet({data}:{data:Obj}){
  return <dl className="packet">{Object.entries(data).map(([k,v])=>v==null?null:<div key={k}><dt>{names[k]??(Number.isInteger(Number(k))?String(Number(k)+1):k)}</dt>
    <dd>{typeof v==="object"?<Packet data={v as Obj}/>:String(v)}</dd></div>)}</dl>;
}
