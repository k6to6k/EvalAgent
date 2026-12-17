import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { Empty, ErrorNotice, PageHeader, Panel, QueryState } from "../components/Common";
import type { V13Batch } from "./types";
import { apiV2 } from "./api";
import { useV13Command } from "./useV13Command";

const topics = {FACTS:"答案要点", EVIDENCE:"证据与等级", QUESTION:"题面与材料", SPECIALIZED:"专项判据", PROCESS:"流程与封存"};
type Topic = keyof typeof topics;
const datasets = ["QA-D1","QA-D2","QA-D3","QA-D4","QA-D4C","QA-D5","QA-D6","QA-D7","SEC-D1","SEC-D2","SEC-D3","SEC-D4","SEC-D5"];

interface Exercise {
  id:string; title:string; dataset:string; manual_version:string; topic:Topic;
  prompt:string; material:string; options:string[];
  attempt?:{choice:number; reason:string; correct:boolean; correct_index:number; explanation:string};
}
interface LearningResponse {
  exercises:Exercise[]; attempted:number; matched:number;
  feedback:{id:string;unit_id:string;dataset:string;manual_version:string;topic:Topic;finding:string;next_step:string;exercise_id?:string}[];
}

function LearningTopic({topic,onChange}:{topic:Topic;onChange:(topic:Topic)=>void}) {
  return <label>学习主题<select value={topic} onChange={e=>onChange(e.target.value as Topic)}>
    {Object.entries(topics).map(([code,label])=><option key={code} value={code}>{label}</option>)}
  </select></label>;
}

function PublishExercise() {
  const cmd=useV13Command();
  const [topic,setTopic]=useState<Topic>("EVIDENCE");
  const [dataset,setDataset]=useState("QA-D1");
  const [title,setTitle]=useState("");
  const [manual,setManual]=useState("");
  const [prompt,setPrompt]=useState("");
  const [material,setMaterial]=useState("");
  const [options,setOptions]=useState("");
  const [correct,setCorrect]=useState(0);
  const [explanation,setExplanation]=useState("");
  const [synthetic,setSynthetic]=useState(false);
  const values=options.split("\n").map(s=>s.trim()).filter(Boolean);
  return <Panel title="发布隔离练习">
    <form className="form-stack" onSubmit={async event=>{
      event.preventDefault();
      if(await cmd.run("/learning/exercises",{dataset,topic,title,manual_version:manual,prompt,material,
        options:values,correct_index:correct,explanation,synthetic})){
        setTitle("");setPrompt("");setMaterial("");setOptions("");setCorrect(0);setExplanation("");setSynthetic(false);
      }
    }}>
      <div className="v13-plan-grid">
        <label>练习数据集<select value={dataset} onChange={e=>setDataset(e.target.value)}>
          {datasets.map(id=><option key={id}>{id}</option>)}</select></label>
        <LearningTopic topic={topic} onChange={setTopic}/>
        <label>适用手册版本<input value={manual} onChange={e=>setManual(e.target.value)} required/></label>
      </div>
      <label>练习标题<input value={title} onChange={e=>setTitle(e.target.value)} required/></label>
      <label>练习问题<textarea value={prompt} onChange={e=>setPrompt(e.target.value)} required/></label>
      <label>合成材料<textarea value={material} onChange={e=>setMaterial(e.target.value)} required/></label>
      <label>备选答案（每行一个）<textarea value={options} onChange={e=>{setOptions(e.target.value);setCorrect(0);}} required/></label>
      <label>标准项<select value={correct} onChange={e=>setCorrect(Number(e.target.value))}>
        {values.map((value,i)=><option key={i} value={i}>{value}</option>)}</select></label>
      <label>判定说明<textarea value={explanation} onChange={e=>setExplanation(e.target.value)} required/></label>
      <label><input type="checkbox" checked={synthetic} onChange={e=>setSynthetic(e.target.checked)}/> 材料为独立编写的合成练习</label>
      <button className="button primary" disabled={!synthetic||values.length<2||values.length>6||cmd.pending}>发布练习</button>
      <ErrorNotice error={cmd.error}/>{cmd.success&&<p role="status">练习已发布</p>}
    </form>
  </Panel>;
}

function Practice({row,canAnswer}:{row:Exercise;canAnswer:boolean}) {
  const cmd=useV13Command();
  const [choice,setChoice]=useState<number>();
  const [reason,setReason]=useState("");
  return <details id={"exercise-"+row.id}>
    <summary>{row.title} · {row.dataset} · {topics[row.topic]}</summary>
    <p>{row.manual_version}</p>
    <p>{row.prompt}</p><pre className="v13-safe-material">{row.material}</pre>
    {row.attempt?<div className="notice info">
      <p>{row.attempt.correct?"本次命中标准项":"本次答案需校准"} · 你的选择 {row.options[row.attempt.choice]}</p>
      <p>标准项 {row.options[row.attempt.correct_index]}</p><p>{row.attempt.explanation}</p>
    </div>:canAnswer?<fieldset>
      <legend>请选择一个答案</legend>
      {row.options.map((value,i)=><label key={i}><input type="radio" name={row.id} checked={choice===i} onChange={()=>setChoice(i)}/>{value}</label>)}
      <label>练习判断依据<textarea value={reason} onChange={e=>setReason(e.target.value)}/></label>
      <button className="button primary" disabled={choice===undefined||!reason.trim()||cmd.pending}
        onClick={()=>void cmd.run("/learning/exercises/"+row.id+"/attempt",{choice,reason})}>封存练习并查看反馈</button>
      <ErrorNotice error={cmd.error}/>
    </fieldset>:<ul>{row.options.map((value,i)=><li key={i}>{value}</li>)}</ul>}
  </details>;
}

export function Learning({canPublish,canAnswer}:{canPublish:boolean;canAnswer:boolean}) {
  const [dataset,setDataset]=useState("");
  const query=useQuery({queryKey:["v13","learning",dataset],queryFn:({signal})=>apiV2<LearningResponse>(
    "/learning"+(dataset?"?dataset="+encodeURIComponent(dataset):""),{signal}
  )});
  return <><PageHeader title="练习与个人反馈" description="先独立完成合成练习，封存后查看本人判定反馈。"/>
    {canPublish&&<PublishExercise/>}
    <label>按数据集筛选<select value={dataset} onChange={e=>setDataset(e.target.value)}>
      <option value="">全部</option>{datasets.map(id=><option key={id}>{id}</option>)}</select></label>
    <QueryState pending={query.isPending} error={query.error}>
      <Panel title="练习库">
        {canAnswer&&<p>本人已封存 {query.data?.attempted??0} 道，命中标准项 {query.data?.matched??0} 道。</p>}
        {query.data?.exercises?.length?query.data.exercises.map(row=><Practice key={row.id} row={row} canAnswer={canAnswer}/>):<Empty title="暂无练习"/>}
      </Panel>
      {canAnswer&&<Panel title="本人作业反馈">
        {query.data?.feedback?.length?query.data.feedback.map(row=><article className="notice info" key={row.id}>
          <h3>{row.unit_id} · {topics[row.topic]}</h3><p>{row.dataset} · {row.manual_version}</p>
          <p>{row.finding}</p><p>{row.next_step}</p>
          {row.exercise_id&&<button className="button" onClick={()=>{
            const exercise=document.getElementById("exercise-"+row.exercise_id);
            if(exercise instanceof HTMLDetailsElement){exercise.open=true;exercise.scrollIntoView({block:"start"});}
          }}>打开推荐练习</button>}
        </article>):<Empty title="暂无个人反馈"/>}
      </Panel>}
    </QueryState>
    <Link to={canAnswer?"/v13/tasks":"/v13/batches"}>{canAnswer?"返回我的核实任务":"进入双标计划发布个人反馈"}</Link>
  </>;
}

export function FeedbackForBatch({batch}:{batch:V13Batch}) {
  const cmd=useV13Command();
  const [topic,setTopic]=useState<Topic>("FACTS");
  const [assignment,setAssignment]=useState("");
  const [finding,setFinding]=useState("");
  const [nextStep,setNextStep]=useState("");
  const [exercise,setExercise]=useState("");
  const exercises=useQuery({queryKey:["v13","learning",batch.dataset],queryFn:({signal})=>apiV2<LearningResponse>(
    "/learning?dataset="+encodeURIComponent(batch.dataset),{signal}
  )});
  return <Panel title="向标注员发送个人反馈">
    <label>已封存的作业<select value={assignment} onChange={e=>setAssignment(e.target.value)}>
      <option value="">请选择本人作业记录</option>{batch.assignments?.filter(row=>row.phase==="REVIEW"&&row.status==="SEALED").map(row=>
        <option key={row.id} value={row.id}>{row.unit_id} · {row.assignee_display_name??row.user_id} · {row.seat}</option>)}
    </select></label>
    <LearningTopic topic={topic} onChange={setTopic}/>
    <label>核实发现<textarea value={finding} onChange={e=>setFinding(e.target.value)}/></label>
    <label>下一次如何判断<textarea value={nextStep} onChange={e=>setNextStep(e.target.value)}/></label>
    <label>推荐练习<select value={exercise} onChange={e=>setExercise(e.target.value)}>
      <option value="">无</option>{exercises.data?.exercises?.map(row=><option key={row.id} value={row.id}>{row.title}</option>)}
    </select></label>
    <button className="button" disabled={!assignment||!finding.trim()||!nextStep.trim()||cmd.pending} onClick={async()=>{
      if(await cmd.run("/learning/feedback",{assignment_id:assignment,topic,finding,next_step:nextStep,exercise_id:exercise||null})){
        setFinding("");setNextStep("");
      }
    }}>发布个人反馈</button>
    <ErrorNotice error={cmd.error??exercises.error}/>{cmd.success&&<p role="status">反馈已发布给该作业标注员</p>}
  </Panel>;
}
