import { useState } from "react";
import { SourceDocument } from "../components/SourceDocument";
import { validLocator } from "../locators";
import type { ContextDocument, ReviewLocator } from "../types";

export function SourceLocatorEditor({ label, contexts, value, onChange, disabled = false }: {
  label: string;
  contexts: ContextDocument[];
  value: ReviewLocator[];
  onChange: (value: ReviewLocator[]) => void;
  disabled?: boolean;
}) {
  const [expanded, setExpanded] = useState(false);
  const [docId, setDocId] = useState<string>();
  const doc = contexts.find(item => item.doc_id === (docId ?? value[0]?.doc_id)) ?? contexts[0];

  function add(locator: ReviewLocator) {
    if (!validLocator(locator, contexts)) return;
    if (value.some(item => item.doc_id === locator.doc_id && item.start === locator.start && item.end === locator.end)) return;
    onChange([...value, locator]);
  }

  return <fieldset className="locator-editor source-locator">
    <legend>{label}</legend>
    {doc && <details onToggle={event => setExpanded(event.currentTarget.open)}>
      <summary>{disabled ? "查看原文标注" : "在原文中标注"}</summary>
      {expanded && <>
        {contexts.length > 1 && <label>
          授权文档
          <select aria-label={`${label} 文档`} value={doc.doc_id} onChange={event => setDocId(event.target.value)}>
            {contexts.map(item => <option key={item.doc_id} value={item.doc_id}>{item.title ?? item.doc_id}</option>)}
          </select>
        </label>}
        {!disabled && <p className="tiny muted">拖选文字，或在原文中右键标记起止位置。选段会自动加入并高亮。</p>}
        <SourceDocument key={doc.doc_id} document={doc} open locators={value} onSelect={disabled ? undefined : add}/>
      </>}
    </details>}
    {value.map((item, index) => <div className="suggestion" key={index}>
      <span>{item.doc_id}{item.page ? ` · 第${item.page}页` : ""}{item.span ? ` · ${item.span}` : ""}</span>
      {item.quote && <blockquote className="locator-quote">{item.quote}</blockquote>}
      {!disabled && <button type="button" className="text-button" onClick={() => onChange(value.filter((_, i) => index !== i))}>
        移除此定位
      </button>}
    </div>)}
  </fieldset>;
}
