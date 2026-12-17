import type {ContextDocument,ReviewLocator} from "../types";
export function excerpt(loc:ReviewLocator,docs:ContextDocument[]){
  const text=docs.find(d=>d.doc_id===loc.doc_id)?.text??"";
  return loc.quote||Array.from(text).slice(loc.start??0,loc.end??80).join("");
}
