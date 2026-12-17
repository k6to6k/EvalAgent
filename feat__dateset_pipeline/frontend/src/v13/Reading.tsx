import {useEffect,useRef,useState} from "react";
import {SourceDocument} from "../components/SourceDocument";
import type {ContextDocument,ReviewLocator} from "../types";
import {excerpt} from "./excerpt";
export function Reader({docs,taskId,selection,choose,disabled}:{docs:ContextDocument[];taskId:string;selection?:ReviewLocator;choose:(ref:ReviewLocator)=>void;disabled:boolean}){
  const key="s4:reading:"+taskId;
  const [search,setSearch]=useState("");
  const [index,setIndex]=useState(()=>Math.min(docs.length-1,Number(sessionStorage.getItem(key))||0));
  const [hit,setHit]=useState(0);
  const area=useRef<HTMLDivElement>(null);
  const results:ReviewLocator[]=[];
  if(search.trim())docs.forEach(d=>{
    let pos=d.text.indexOf(search);
    while(pos>=0&&results.length<500){
      const start=Array.from(d.text.slice(0,pos)).length;
      results.push({doc_id:d.doc_id,start,end:start+Array.from(search).length,quote:search});
      pos=d.text.indexOf(search,pos+search.length);
    }
  });
  const active=results[hit];
  const doc=docs.find(d=>d.doc_id===active?.doc_id)??docs[index];
  useEffect(()=>{
    const el=area.current;
    if(!el||!doc)return;
    const offset=key+":"+doc.doc_id;
    el.scrollTop=Number(sessionStorage.getItem(offset))||0;
    function remember(){if(el)sessionStorage.setItem(offset,String(el.scrollTop));}
    el.addEventListener("scroll",remember);
    return ()=>el.removeEventListener("scroll",remember);
  },[key,doc]);
  useEffect(()=>{
    if(!selection)return;
    const target=docs.findIndex(d=>d.doc_id===selection.doc_id);
    if(target>=0){setSearch("");setIndex(target);sessionStorage.setItem(key,String(target));}
  },[selection,docs,key]);
  useEffect(()=>{
    if(!selection&&!search)return;
    const frame=requestAnimationFrame(()=>{
      const mark=area.current?.querySelector("mark");
      if(mark&&area.current)area.current.scrollTop+=mark.getBoundingClientRect().top-area.current.getBoundingClientRect().top-area.current.clientHeight/3;
    });
    return ()=>cancelAnimationFrame(frame);
  },[selection,search,hit,doc]);
  if(!doc)return null;
  return <div className="reader">
    <label>授权文档<select value={doc.doc_id} onChange={e=>{setSearch("");setIndex(e.target.selectedIndex);sessionStorage.setItem(key,String(e.target.selectedIndex));}}>{docs.map(d=><option key={d.doc_id}>{d.doc_id}</option>)}</select></label>
    <div className="desk-actions"><input aria-label="查找原文" placeholder="查找原文" type="search" value={search} onChange={e=>{setHit(0);setSearch(e.target.value);}}/>
      {search&&<><small>{results.length?hit+1:0} / {results.length}{results.length===500?"+":""}</small>
      {[-1,1].map(n=><button key={n} type="button" className="button" disabled={!results.length} onClick={()=>setHit((hit+n+results.length)%results.length)}>{n<0?"上一处":"下一处"}</button>)}</>}
    </div>
    <div className="desk-actions">{[-1,1].map(n=><button type="button" key={n} className="button" onClick={()=>area.current?.scrollBy({top:n*area.current.clientHeight*.75,behavior:"smooth"})}>{n<0?"上文":"下文"}</button>)}
    <small>选中原文后可关联右侧事实</small></div>
    <div ref={area} className="reading-body"><SourceDocument key={doc.doc_id} document={doc} open locators={active?[active]:selection?[selection]:[]} onSelect={disabled?undefined:choose}/></div>
    {selection&&<p className="quote-preview">已选 {selection.doc_id} · {excerpt(selection,docs).slice(0,100)}</p>}
  </div>;
}
