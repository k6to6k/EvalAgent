import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { PageHeader, Panel, QueryState } from "../components/Common";
import { apiV2 } from "./api";

type Group = {
  id:string; batch:string; revision:string; mode:string; dataset:string; round:number; seat:string;
  total:number; blind:number; done:number; paused:number;
  tasks:{unit:string; blind:string|null; review:string|null; paused:boolean}[];
};
type Person = {id:string; username:string; name:string; active:boolean; groups:Group[]};
const endpoint = "/annotator-progress";
const timestamp = (date:string|null) => date ? new Date(date).toLocaleString("zh-CN", {hour12:false}) : "—";

function sum(groups:Group[]) {
  const count = (key:"total"|"blind"|"done"|"paused") => groups.reduce((n,g)=>n+g[key],0);
  return {total:count("total"), blind:count("blind"), done:count("done"), paused:count("paused")};
}

export function AnnotatorProgress() {
  const [search, setSearch] = useState("");
  const [mode, setMode] = useState("");
  const [batch, setBatch] = useState("");
  const [selected, select] = useState("");
  const [pending, setPending] = useState(false);
  const list = useQuery({queryKey:["progress"],queryFn:()=>apiV2<{items:Person[]}>(endpoint), refetchInterval:30000});
  const detail = useQuery({queryKey:["progress",selected],enabled:!!selected,refetchInterval:30000,
    queryFn:()=>apiV2<{items:Person[]}>(endpoint+"?user_id="+encodeURIComponent(selected))});
  const people = list.data?.items ?? [];
  const match = (g:Group) => (!mode || mode===g.mode) && (!batch || g.batch===batch);
  const rows = people.filter(p=>(p.username+" "+p.name).toLowerCase().includes(search.trim().toLowerCase()))
    .map(p=>({...p,...sum(p.groups.filter(match))}))
    .filter(p=>(!pending || p.done<p.total) && ((!batch&&!mode) || p.total>0));
  const totals = sum(rows.flatMap(p=>p.groups.filter(match)));
  const person = rows.find(p=>p.id===selected);
  return <>
    <PageHeader title="标注员进度" description="按当前有效分派统计，每题每人计一份。复核封存即个人完成，含接续的原核实记录。每 30 秒刷新。" />
    <Panel title="人员与分派">
      <div className="inline-form">
        <label>标注员<input placeholder="姓名或账号" value={search} onChange={e=>setSearch(e.target.value)}/></label>
        <label>范围<select value={mode} onChange={e=>setMode(e.target.value)}><option value="">全部</option><option value="formal">正式</option><option value="demo">演示</option></select></label>
        <label>来源批次<select value={batch} onChange={e=>setBatch(e.target.value)}><option value="">全部批次</option>
          {[...new Set(people.flatMap(p=>p.groups.map(g=>g.batch)))].sort().map(b=><option key={b}>{b}</option>)}
        </select></label>
        <label className="checkbox-label"><input type="checkbox" checked={pending} onChange={e=>setPending(e.target.checked)}/>只看有待办</label>
        <button className="button" onClick={()=>{void list.refetch(); if(selected) void detail.refetch();}}>刷新进度</button>
      </div>
      <QueryState pending={list.isPending} error={list.error}>
        <p>{rows.length} 人 · 已分派 {totals.total} 份 · 已完成 {totals.done} 份 · 剩余 {totals.total-totals.done} 份（含暂停 {totals.paused} 份）</p>
        <div className="table-scroll"><table><thead><tr>{["姓名 / 账号","已分派","独立已封存","复核已封存","剩余","其中暂停","完成率","任务"].map(h=><th key={h}>{h}</th>)}</tr></thead>
          <tbody>{rows.map(p=><tr key={p.id}>
            <td>{p.name} · {p.username}{!p.active && "（已停用）"}</td><td>{p.total}</td><td>{p.blind}</td><td>{p.done}</td><td>{p.total-p.done}</td><td>{p.paused}</td>
            <td>{p.total ? <><progress max={p.total} value={p.done} style={{width:80}}/> {(100*p.done/p.total).toFixed(1)}%</> : "未分派"}</td>
            <td><button className="button" disabled={!p.total} onClick={()=>select(selected===p.id?"":p.id)}>{selected===p.id?"收起":"查看明细"}</button></td>
          </tr>)}</tbody>
        </table></div>
        {!rows.length && <p>没有符合条件的标注员。</p>}
      </QueryState>
    </Panel>
    {person && <Panel title={person.name+" · 任务明细"}>
      <QueryState pending={detail.isPending} error={detail.error}>
        {detail.data?.items[0]?.groups.filter(match).map(g=><details key={g.id+g.seat} open>
          <summary>{g.batch} · {g.revision} · {g.dataset} · 第 {g.round} 轮 · {g.seat} 席 · 完成 {g.done}/{g.total}</summary>
          <Link to={"/v13/batches/"+g.id}>查看双标计划</Link>
          <div className="table-scroll"><table><thead><tr><th>题号</th><th>状态</th><th>独立封存时间</th><th>复核封存时间</th></tr></thead>
            <tbody>{g.tasks.map(t=><tr key={t.unit}><td>{t.unit}</td><td>{t.review?"已完成":t.paused?"已暂停":t.blind?"待复核":"待独立判断"}</td><td>{timestamp(t.blind)}</td><td>{timestamp(t.review)}</td></tr>)}</tbody>
          </table></div>
        </details>)}
      </QueryState>
    </Panel>}
  </>;
}
