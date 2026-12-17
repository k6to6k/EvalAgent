import {AttachmentEditor,Report,RunEditor,Packet} from "./Editors";
import {useState} from "react";
import {useQuery} from "@tanstack/react-query";
import type {User} from "../types";
import {ErrorNotice,Panel,QueryState} from "../components/Common";
import {apiV2} from "./api";
import {useV13Command} from "./useV13Command";

type Json=Record<string,unknown>;
type Case={grade_choices?:{original:Record<string,number>;proposals:Record<string,number>[]};supplement?:boolean;documents?:{key:string;text:string}[];id:string;material:Json;assigned_at:string;initial?:string;question?:string;reviews?:Json[];gold?:Json;audit?:boolean;versions?:Json[]};
const pretty=(x:unknown)=>JSON.stringify(x,null,2);

export function ExpertSelect({users,value,change}:{users:User[];value:string;change:(v:string)=>void}) {
  return <label>独立专家<select value={value} onChange={e=>change(e.target.value)}>
    <option value="">请选择</option>{users.filter(x=>x.active&&x.roles.includes("arbitrator")).map(x=>
      <option key={x.id} value={x.id}>{x.display_name} · {x.person_id}</option>)}</select></label>;
}

function Supplement({item}:{item:Case}){
  const [grades,setGrades]=useState<Record<string,number>>({});
  const [reason,setReason]=useState("");
  const cmd=useV13Command();
  return <Panel title="匿名文档补判">
    <p>{item.question}</p><p>0 无关 · 1 背景 · 2 部分支持 · 3 直接支持</p>
    {item.documents?.map(doc=><fieldset key={doc.key}><pre className="v13-safe-material">{doc.text}</pre>
      <label>支持程度<select value={grades[doc.key]??""} onChange={e=>setGrades({...grades,[doc.key]:Number(e.target.value)})}>
        <option value="" disabled>请选择</option>{[0,1,2,3].map(v=><option key={v}>{v}</option>)}</select></label></fieldset>)}
    <label>判断依据<textarea value={reason} onChange={e=>setReason(e.target.value)}/></label>
    <button className="button" disabled={cmd.pending||!reason.trim()||Object.keys(grades).length!==item.documents?.length}
      onClick={()=>void cmd.run("/units/"+item.id+"/pool-result",{grades,reason})}>封存补判</button>
    <ErrorNotice error={cmd.error}/>
  </Panel>;
}

function ExpertCard({item}:{item:Case}){
  const [reason,setReason]=useState("");
  const [citation,setCitation]=useState("");
  const [action,setAction]=useState("");
  const [finalGrades,setGrades]=useState<Record<string,number>>({});
  const choices=item.grade_choices;
  const original=choices?.original??{};
  const conflicts=Object.keys(original).filter(k=>choices?.proposals.some(g=>g[k]!==original[k]));
  const incomplete=!!choices&&action==="REVISE"&&conflicts.some(k=>finalGrades[k]===undefined);
  const [a,setA]=useState(false),[b,setB]=useState(false);
  const cmd=useV13Command();
  const options=item.audit?{SAME:"相同",A:"A 更好",B:"B 更好",INSUFFICIENT:"证据不足"}:
    {KEEP:"维持原稿",REVISE:"修订",MATERIAL:"补材",RETURN:"退回 S2",DEFER:"暂无法裁决"};
  return <Panel title={(item.audit?"匿名抽查":"独立仲裁")+" · "+new Date(item.assigned_at).toLocaleString()}>
    <Packet data={item.material}/>
    {item.initial&&<><p>已封存判断 · {item.initial}</p><p>疑问 · {item.question}</p>
      <Packet data={item.gold??{}}/>{item.reviews?.map((r,i)=><div key={i}><h4>匿名复核 {i+1}</h4><Packet data={r}/></div>)}
      <label>原文引用或缺失范围<textarea value={citation} onChange={e=>setCitation(e.target.value)}/></label></>}
    {item.versions?.map((v,i)=><fieldset key={i}><legend>版本 {i?"B":"A"}</legend>
      <Packet data={v}/>
      <label><input type="checkbox" checked={i?b:a} onChange={e=>(i?setB:setA)(e.target.checked)}/>存在实质错误</label></fieldset>)}
    {(item.initial||item.audit)&&<label>结论<select value={action} onChange={e=>setAction(e.target.value)}>
      <option value="" disabled>请选择结论</option>{Object.entries(options).map(([k,v])=><option key={k} value={k}>{v}</option>)}</select></label>}
    {choices&&<div className="pilot-editor"><h3>文档等级裁决</h3>
      <p>维持原稿将保留原等级。选择修订时请逐篇裁定，系统保留匿名原始意见并应用裁决。</p>
      {conflicts.map(id=><div key={id}><strong>{id} · 原等级 {original[id]}</strong>
        <p>两份独立意见 · {choices.proposals.map(g=>g[id]===-1?"移除":g[id]+" 级").join(" / ")}</p>
        {action==="REVISE"&&<label>最终等级<select value={finalGrades[id]??""} onChange={e=>setGrades({...finalGrades,[id]:Number(e.target.value)})}>
          <option disabled value="">请选择</option>{[3,2,1,0,-1].map(n=><option value={n} key={n}>{n===-1?"移除":n+" 级"}</option>)}
        </select></label>}
      </div>)}</div>}
    <label>{item.initial||item.audit?"判断依据":"请先依据原文形成独立判断，封存后再查看匿名分歧"}<textarea value={reason} onChange={e=>setReason(e.target.value)}/></label>
    <button className="button primary" disabled={cmd.pending||incomplete||!reason.trim()||!!item.initial&&!citation.trim()||!!(item.audit||item.initial)&&!action}
      onClick={()=>void(item.audit?cmd.run("/units/"+item.id+"/audit-result",{better:action,error_a:a,error_b:b,reason}):
        cmd.run("/issues/"+item.id+"/expert",{action:item.initial?action:"INITIAL",reason,citation,...(choices&&action==="REVISE"?{final_grades:{...original,...finalGrades}}:{})}))}>
      {item.initial||item.audit?"封存结论":"封存首次判断"}</button>
    <ErrorNotice error={cmd.error}/>{cmd.success&&<p role="status">{cmd.success}</p>}
  </Panel>;
}

export function ExpertInbox(){
  const query=useQuery({queryKey:["v13","expert-inbox"],queryFn:({signal})=>apiV2<{items:Case[]}>("/expert-inbox",{signal})});
  return <QueryState pending={query.isPending} error={query.error}>
    <h2>专家待办 · {query.data?.items.length??0}</h2>
    {query.data?.items.map(item=>item.supplement?<Supplement key={"pool"+item.id} item={item}/>:<ExpertCard key={item.id+String(!!item.initial)} item={item}/>)}
  </QueryState>;
}

type History={supplement?:Json;versions:{body:Json}[];revision:string};
function AttachmentForm({unit,history,expert}:{unit:string;history:History;expert:string}){
  const last=history.versions.at(-1)?.body;
  const [text,setText]=useState(()=>pretty({...((last?.revision===history.revision)?last:{
    facts:[],grades:{},defects:[],minutes:null,edit:"NONE"}),revision:history.revision,version:history.versions.length,reason:""}));
  const [run,setRun]=useState(pretty({k:5,systems:{系统一:{ranking:[],answers:{}}}}));
  const [result,setResult]=useState<Json>();
  const cmd=useV13Command();
  async function send(compare:boolean){
    try{
      const response=await cmd.run("/units/"+unit+(compare?"/compare":"/pilot"),JSON.parse(compare?run:text));
      if(compare)setResult(response);else if(response){setResult(undefined);setText(pretty({...JSON.parse(text),version:response.version,reason:""}));}
    }catch{cmd.setError(new Error("请检查 JSON 格式"));}
  }
  return <>
    <p>共 {history.versions.length} 版。只保存为试验附件，正式交付内容不变。换版后请手动合并差异。</p>
    <details><summary>事实与缺陷填写示例</summary><pre className="v13-safe-material">{pretty({
      facts:[{fact_id:"F001",source_point_keys:["P001"],canonical_text:"五天内",required:true,acceptable_variants:["五日内"],
        evidence_any_of:[{all_of:["E1"]},{all_of:["E2","E3"]}],scoring_rule_version:"pilot-v1"}],
      grades:{E1:3,E2:2,E3:2},defects:[{defect_id:"D1",kind:"OMISSION",impact:"期限遗漏",fix:"补充期限"}],
      edit:"SUBSTANTIVE",minutes:10,reason:"确认等价路径"})}</pre></details>
    <details><summary>查看封存历史</summary><pre className="v13-safe-material">{pretty(history.versions)}</pre></details>
    <AttachmentEditor text={text} set={setText}/>
    <details><summary>高级附件编辑</summary><label>事实、证据、缺陷与工时 JSON<textarea rows={12} value={text} onChange={e=>setText(e.target.value)}/></label></details>
    <button className="button" disabled={cmd.pending} onClick={()=>void send(false)}>封存新版本</button>
    <RunEditor text={run} set={setRun}/>
    <details><summary>高级系统输入</summary><label>各系统检索顺序和逐事实回答 JSON<textarea rows={7} value={run} onChange={e=>setRun(e.target.value)}/></label></details>
    <button className="button" disabled={cmd.pending||!history.versions.length} onClick={()=>void send(true)}>对所有版本重算</button>
    <button className="button" disabled={!expert||cmd.pending||!history.versions.length} onClick={()=>{
      try{void cmd.run("/units/"+unit+"/pool",{expert_id:expert,comparison:JSON.parse(run),version:history.versions.length});}
      catch{cmd.setError(new Error("请检查系统结果格式"));}
    }}>合并未判文档并分派匿名补判</button>
    {history.supplement&&<details><summary>补判状态与全系统前后得分</summary><Packet data={history.supplement}/></details>}
    {result&&<Packet data={result}/>}
    <ErrorNotice error={cmd.error}/>{cmd.success&&!result&&<p>{cmd.success}</p>}
  </>;
}

export function Pilot({source,unit,users,sources}:{source:string;unit:string;users:User[];sources:{id:string;batch_id:string}[]}){
  const [expert,setExpert]=useState("");
  const cmd=useV13Command();
  const [baseline,setBaseline]=useState("");
  const trend=useQuery({queryKey:["v13","feedback-change",source,baseline],enabled:!!baseline,
    queryFn:({signal})=>apiV2<Json>("/imports/"+source+"/feedback-change/"+baseline,{signal})});
  const [opened,setOpened]=useState(false);
  const history=useQuery({queryKey:["v13","pilot",unit],enabled:opened&&!!unit,queryFn:({signal})=>apiV2<History>("/units/"+unit+"/pilot",{signal})});
  const feedback=useQuery({queryKey:["v13","feedback",source],enabled:false,queryFn:({signal})=>apiV2<Json>("/imports/"+source+"/feedback",{signal})});
  return <details onToggle={e=>setOpened(e.currentTarget.open)}><summary>试验金标、独立抽查与 S2/S3 反馈</summary>
    <ExpertSelect users={users} value={expert} change={setExpert}/>
    <button className="button" disabled={!expert||cmd.pending} onClick={()=>void cmd.run("/imports/"+source+"/audit-sample",{expert_id:expert,target:unit||null})}>
      {unit?"定向复查当前题":"从已通过题中随机抽取一题"}</button>
    <button className="button" onClick={()=>void feedback.refetch()}>生成分组质量报告</button>
    <label>对照批次<select value={baseline} onChange={e=>setBaseline(e.target.value)}>
      <option value="">按同题型、同难度比较缺陷率和返修次数</option>
      {sources.filter(s=>s.id!==source).map(s=><option key={s.id} value={s.id}>{s.batch_id}</option>)}</select></label>
    <ErrorNotice error={trend.error}/>
    {trend.data&&<Packet data={trend.data}/>}
    {feedback.data&&<><a download="s4-feedback.json" href={"data:application/json;charset=utf-8,"+encodeURIComponent(pretty(feedback.data))}>下载反馈 JSON</a>
      <Report data={feedback.data}/><details><summary>原始明细</summary><pre className="v13-safe-material">{pretty(feedback.data)}</pre></details></>}
    <ErrorNotice error={cmd.error??feedback.error??history.error}/>{cmd.success&&<p>{cmd.success}</p>}
    {unit&&history.data?.versions&&<AttachmentForm expert={expert} key={unit} unit={unit} history={history.data}/>}
  </details>;
}
