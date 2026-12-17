import { useEffect, useRef, useState } from "react";

/** Hold only in-memory state. Draft versions and conflicts are checked by the API. */
export function useDraftSave<T>(payload:T, save:((value:T)=>Promise<void>)|undefined, enabled:boolean) {
  const serialized = JSON.stringify(payload);
  const [stored,setStored] = useState(serialized);
  const [status,setStatus] = useState("");
  const [busy,setBusy] = useState(false);
  const latest = useRef(save);
  useEffect(()=>{latest.current=save;},[save]);
  const dirty = enabled && serialized!==stored;
  useEffect(()=>{
    if(!dirty)return;
    const warn=(event:BeforeUnloadEvent)=>{event.preventDefault();event.returnValue="";};
    window.addEventListener("beforeunload",warn);
    const navigate=(event:MouseEvent)=>{
      if(event.target instanceof Element && event.target.closest("a[href]") && !event.ctrlKey && !event.metaKey &&
         !window.confirm("本题还有未保存内容，离开会丢失修改。仍要离开吗？")){
        event.preventDefault();event.stopPropagation();
      }
    };
    const retry=()=>setStatus("");
    window.addEventListener("online",retry);
    document.addEventListener("click",navigate,true);
    return ()=>{
      window.removeEventListener("beforeunload",warn);
      window.removeEventListener("online",retry);
      document.removeEventListener("click",navigate,true);
    };
  },[dirty]);
  useEffect(()=>{
    if(!dirty || busy || status.startsWith("自动保存失败"))return;
    const timer=window.setTimeout(()=>{
      const action=latest.current;
      if(!action)return;
      setBusy(true);
      void action(JSON.parse(serialized) as T).then(()=>{
        setStored(serialized);
        setStatus("草稿已自动保存 · "+new Date().toLocaleTimeString());
      }).catch((error:unknown)=>{
        setStatus("自动保存失败，请手动保存或核对版本。"+(error instanceof Error?error.message:""));
      }).finally(()=>setBusy(false));
    },1800);
    return ()=>window.clearTimeout(timer);
  },[dirty,serialized,busy,status]);
  function saved() {setStored(serialized);setStatus("");}
  return {busy,saved,message:enabled?(busy?"正在保存…":dirty&&!status.startsWith("自动保存失败")?"有未保存的修改":status):""};
}
