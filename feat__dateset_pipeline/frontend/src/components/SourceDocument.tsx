import { BookOpen } from "lucide-react";
import { useState, type MouseEvent } from "react";
import type { ContextDocument, Locator, ReviewLocator } from "../types";
import { safeText } from "../format";

const fields = [
  ["valid_from", "有效起始"],
  ["valid_until", "有效截止"],
  ["version", "文档版本"],
  ["page", "页码"],
  ["start", "起始位置"],
  ["end", "终止位置"],
  ["acl_context", "权限背景"],
  ["license", "许可"],
  ["source_url", "来源地址"],
  ["sha256", "原文SHA-256"],
] as const;

function characterPosition(source: HTMLElement, node: Node, offset: number): number | null {
  if (!source.contains(node)) return null;
  const prefix = source.ownerDocument.createRange();
  prefix.selectNodeContents(source);
  prefix.setEnd(node, offset);
  return Array.from(prefix.toString()).length;
}

export function SourceDocument({
  document,
  open = false,
  locators = [],
  onSelect,
}: {
  document: ContextDocument;
  open?: boolean;
  locators?: Locator[];
  onSelect?: (locator: ReviewLocator) => void;
}) {
  const [startPosition, setStartPosition] = useState<number | null>(null);
  const [menu, setMenu] = useState<{ left: number; top: number; position: number } | null>(null);
  const metadata = fields.filter(([key]) => document[key] != null);
  const chars = Array.from(document.text);
  const ranges = locators.filter(
    (item) =>
      item.doc_id === document.doc_id &&
      Number.isInteger(item.start) &&
      Number.isInteger(item.end) &&
      item.start! >= 0 &&
      item.end! <= chars.length &&
      item.start! < item.end!,
  );
  const boundaries = [
    ...new Set([
      0,
      chars.length,
      ...ranges.flatMap((item) => [item.start!, item.end!]),
    ]),
  ].sort((a, b) => a - b);
  const highlighted = boundaries.slice(0, -1).map((start, index) => {
    const end = boundaries[index + 1];
    const text = chars.slice(start, end).join("");
    return ranges.some((item) => item.start! <= start && item.end! >= end) ? (
      <mark key={start}>{text}</mark>
    ) : (
      text
    );
  });

  function selectExcerpt(first: number, second: number) {
    const start = Math.min(first, second);
    const end = Math.max(first, second);
    const quote = chars.slice(start, end).join("");
    if (!quote.trim()) return;
    setStartPosition(null);
    onSelect?.({
      doc_id: document.doc_id,
      start,
      end,
      quote,
      ...(document.version != null ? { context_version: String(document.version) } : {}),
      ...(document.sha256 != null ? { context_sha256: String(document.sha256) } : {}),
    });
  }

  function selectText(source: HTMLElement) {
    const selection = source.ownerDocument.getSelection();
    if (!selection?.rangeCount || selection.isCollapsed) return;
    const range = selection.getRangeAt(0);
    const start = characterPosition(source, range.startContainer, range.startOffset);
    const end = characterPosition(source, range.endContainer, range.endOffset);
    if (start !== null && end !== null) {
      selection.removeAllRanges();
      selectExcerpt(start, end);
    }
  }

  function showSelectionMenu(event: MouseEvent<HTMLPreElement>) {
    const source = event.currentTarget;
    const owner = source.ownerDocument;
    const caret = owner.caretPositionFromPoint?.(event.clientX, event.clientY);
    const fallback = caret ? null : owner.caretRangeFromPoint?.(event.clientX, event.clientY);
    const point = caret
      ? { node: caret.offsetNode, offset: caret.offset }
      : fallback && { node: fallback.startContainer, offset: fallback.startOffset };
    if (!point) return;
    const position = characterPosition(source, point.node, point.offset);
    if (position === null) return;
    event.preventDefault();
    setMenu({
      left: Math.max(4, Math.min(event.clientX, window.innerWidth - 152)),
      top: Math.max(4, Math.min(event.clientY, window.innerHeight - 128)),
      position,
    });
  }

  return (
    <details className="context-document" open={open}>
      <summary>
        <BookOpen size={16} />
        <strong>{document.title ?? document.doc_id}</strong>
        <span className="mono tiny">{document.doc_id}</span>
      </summary>
      {metadata.length > 0 && (
        <dl className="document-metadata">
          {metadata.map(([key, title]) => (
            <div key={key}>
              <dt>{title}</dt>
              <dd>{safeText(document[key])}</dd>
            </div>
          ))}
        </dl>
      )}
      {onSelect && startPosition !== null && (
        <div className="source-selection-status">
          <span role="status">已标记起点。请在该文档右键设置终点。</span>
          <button type="button" className="text-button" onClick={() => setStartPosition(null)}>清除起点</button>
        </div>
      )}
      <pre
        className="source-text"
        tabIndex={onSelect ? 0 : undefined}
        onMouseUp={onSelect ? (event) => {
          if (event.button === 0) selectText(event.currentTarget);
        } : undefined}
        onKeyUp={onSelect ? (event) => selectText(event.currentTarget) : undefined}
        onTouchEnd={onSelect ? (event) => selectText(event.currentTarget) : undefined}
        onContextMenu={onSelect ? showSelectionMenu : undefined}
      >{highlighted}</pre>
      {onSelect && menu && (
        <div
          className="source-selection-menu"
          role="group"
          aria-label="原文定位"
          style={{ left: menu.left, top: menu.top }}
          onKeyDown={(event) => { if (event.key === "Escape") setMenu(null); }}
          onBlur={(event) => { if (!event.currentTarget.contains(event.relatedTarget)) setMenu(null); }}
        >
          <button type="button" autoFocus onClick={() => { setStartPosition(menu.position); setMenu(null); }}>设为起点</button>
          <button
            type="button"
            disabled={startPosition === null || startPosition === menu.position}
            onClick={() => { if (startPosition !== null) selectExcerpt(startPosition, menu.position); setMenu(null); }}
          >设为终点</button>
          <button type="button" onClick={() => setMenu(null)}>取消</button>
        </div>
      )}
    </details>
  );
}
