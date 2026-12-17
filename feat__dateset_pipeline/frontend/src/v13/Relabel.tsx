import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { ErrorNotice, Panel, QueryState } from "../components/Common";
import { useList } from "../hooks";
import type { User } from "../types";
import { apiV2 } from "./api";
import { Packet } from "./Editors";
import { ExpertSelect } from "./Pilot";
import { useV13Command } from "./useV13Command";

export type RelabelState = {
  RELABEL_ASSIGNED?: { expert_id:string; reason:string; sample_unit_ids:string[] };
  RELABEL_INITIAL?: { reason:string };
  RELABEL_DECIDED?: { outcome:string; reason:string };
  RELABEL_CALIBRATED?: { manual_version:string; changes:string };
};

export function RelabelManagement({batchId,manual,state}:{batchId:string;manual:string;state:RelabelState}) {
  const [expert,setExpert]=useState("");
  const [reason,setReason]=useState("");
  const [manualVersion,setManual]=useState(manual);
  const [changes,setChanges]=useState("");
  const users=useList<User>("/users");
  const cmd=useV13Command();
  const url="/batches/"+batchId+"/relabel-review";
  const decision=state.RELABEL_DECIDED;
  const calibration=state.RELABEL_CALIBRATED;
  return <Panel title="重标仲裁与口径校准">
    <p>{decision?({RELABEL:"专家已裁定重标",RETURN_TO_S2:"专家建议退回 S2",DEFER:"专家建议补充依据后另行处理"} as Record<string,string>)[decision.outcome]:
      state.RELABEL_INITIAL?"专家已封存初判":state.RELABEL_ASSIGNED?"等待专家初判":"待分派独立专家"}</p>
    {decision&&<p>{decision.reason}</p>}
    {(!decision||decision.outcome==="DEFER")&&<>
      <ExpertSelect users={users.data?.items??[]} value={expert} change={setExpert}/>
      <label>分派或转派依据<textarea value={reason} onChange={e=>setReason(e.target.value)}/></label>
      <button className="button" disabled={!expert||!reason.trim()||cmd.pending} onClick={()=>void cmd.run(url,{action:"ASSIGN",expert_id:expert,reason})}>分派重标仲裁</button>
    </>}
    {decision?.outcome==="RETURN_TO_S2"&&<p>请在本页登记实际退回 S2 的处置。</p>}
    {decision?.outcome==="RELABEL"&&<>
      {calibration&&<p>校准已封存 · {calibration.manual_version} · {calibration.changes}</p>}
      <label>校准手册版本<input value={manualVersion} onChange={e=>setManual(e.target.value)}/></label>
      <label>校准口径<textarea value={changes} onChange={e=>setChanges(e.target.value)} placeholder="记录容易误判的例子、统一判定和如何避免再次发生"/></label>
      <label>校准依据<textarea value={reason} onChange={e=>setReason(e.target.value)}/></label>
      <button className="button" disabled={cmd.pending||!changes.trim()||!reason.trim()||!manualVersion.trim()}
        onClick={()=>void cmd.run(url,{action:"CALIBRATE",manual_version:manualVersion,changes,reason})}>封存校准口径</button>
    </>}
    <ErrorNotice error={cmd.error}/>
    {cmd.success&&<p role="status">{cmd.success}</p>}
  </Panel>;
}

interface ExpertRound {
  batch_id:string; dataset:string; scope_count:number; initial?:{reason:string};
  kappa?:number|null; action?:string;
  samples:{unit_id:string;material:Record<string,unknown>;gold?:Record<string,unknown>;reviews?:Record<string,unknown>[]}[];
}
function RoundCase({row}:{row:ExpertRound}) {
  const cmd=useV13Command();
  const [reason,setReason]=useState("");
  const [outcome,setOutcome]=useState("");
  return <Panel title={row.dataset+" · 重标仲裁"}>
    <p>抽查 {row.samples.length} 题，本组共 {row.scope_count} 题。</p>
    {row.initial&&<p>已封存初判 · {row.initial.reason} · 原始 κ {row.kappa??"不适用"}</p>}
    {row.samples.map(sample=><details key={sample.unit_id}><summary>{sample.unit_id}</summary>
      <Packet data={sample.material}/>
      {row.initial&&<><Packet data={sample.gold??{}}/>{sample.reviews?.map((review,i)=><section key={i}><h4>匿名意见 {i+1}</h4><Packet data={review}/></section>)}</>}
    </details>)}
    {row.initial&&<label>重标裁决<select value={outcome} onChange={e=>setOutcome(e.target.value)}>
      <option value="">请选择</option><option value="RELABEL">校准后重标</option><option value="RETURN_TO_S2">退回 S2</option><option value="DEFER">补充依据</option>
    </select></label>}
    <label>{row.initial?"裁决理由和校准建议":"阅读授权原文后填写独立初判"}<textarea value={reason} onChange={e=>setReason(e.target.value)}/></label>
    <button className="button primary" disabled={!reason.trim()||cmd.pending||!!row.initial&&!outcome} onClick={async()=>{
      const result=await cmd.run("/batches/"+row.batch_id+"/relabel-review",row.initial?{action:"DECIDE",outcome,reason}:{action:"INITIAL",reason});
      if(result)setReason("");
    }}>{row.initial?"封存重标裁决":"封存重标初判"}</button>
    <ErrorNotice error={cmd.error}/>
  </Panel>;
}

export function RelabelInbox() {
  const query=useQuery({queryKey:["v13","my-relabel"],queryFn:({signal})=>apiV2<{items:ExpertRound[]}>("/me/relabel-reviews",{signal})});
  return <QueryState pending={query.isPending} error={query.error}>
    {query.data?.items?.map(row=><RoundCase key={row.batch_id} row={row}/>)}
  </QueryState>;
}
