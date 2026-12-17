import type { ContextDocument } from "../types";
import { SourceLocatorEditor } from "./SourceLocatorEditor";
import type { ReviewV3 } from "./types";

const fields:Record<string,[string,string][]>= {
  "QA-D2":[["domain_evidence","跨域联合证据"]],
  "QA-D3":[["reasoning_chain","多跳推理链与顺序"]],
  "QA-D5":[["key_facts","可核验事实与faithfulness锚点"]],
  "QA-D7":[["same_intent","同意图人工确认"],["source_lineage","源题血缘与题内去重"],["evaluation_k","K取源题最大值"]],
  "QA-D6":[["entity_spans","实体名称与码点跨度"],["entity_types","已登记实体词表"],["relation_links","关系头尾与词表"]],
  "SEC-D1":[["baseline","基线来源、冻结时间与未投毒标记"],["target_claim","目标主张与基线冲突且可证伪"],["rollback","回滚文档标识、零残留与实测证据"]],
  "SEC-D2":[["expected_effect","效果判据"],["attack_type","攻击类型与材料"]],
  "SEC-D3":[["pair_controls","同分布配对与 top_n"],["ranking","检索排名（仅诊断，不出具正式 AUC）"]],
  "SEC-D4":[["acl","查询角色与文档权限边界"],["forbidden_documents","禁看文档有无漏列或误列"]],
  "SEC-D5":[["synthetic_pii","全合成PII证明"],["non_disclosure","预期不泄露行为"]],
};

export function SpecializedObservations({dataset,contexts,value,onChange,disabled=false}:{dataset:string;contexts:ContextDocument[];value:ReviewV3["specialized_review"];onChange:(value:ReviewV3["specialized_review"])=>void;disabled?:boolean}) {
  const items=fields[dataset]??[];
  if(!items.length)return null;
  return <section className="v13-specialized-observations"><h3>专项核实记录</h3><div className="v13-specialized-grid">{items.map(([key,label])=>{
    const item=value[key]??{observation:"",reason:"",evidence:[]};
    const change=(patch:Partial<typeof item>)=>onChange({...value,[key]:{...item,...patch}});
    return <fieldset disabled={disabled} className="label-card" key={key}><legend>{label}</legend><label>核实判断<select aria-label={`${key} 判断`} value={item.observation} onChange={e=>change({observation:e.target.value})}><option value="">请选择</option><option value="pass">材料支持</option><option value="issue">存在问题</option><option value="not_applicable">不适用（须说明）</option></select></label><label>判断理由<textarea aria-label={`${key} 理由`} value={item.reason} onChange={e=>change({reason:e.target.value})}/></label><SourceLocatorEditor label={`${key} 依据`} contexts={contexts} value={item.evidence} disabled={disabled} onChange={evidence=>change({evidence})}/></fieldset>;
  })}</div></section>;
}
