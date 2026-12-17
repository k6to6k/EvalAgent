export const DEFAULT_SNIPPETS: string[] = [
  "定位即依据，与候选要点一致。",
  "与草案一致，沿用原等级。",
  "背景相关，与答案无直接关系，归 ranking。",
  "无关文档，已登记查范围。",
  "与草案一致。",
  "数据集规则已锁定，沿用。",
];

const STORAGE_KEY = "s4.reason.snippets";

export function loadSnippets(): string[] {
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    if (!raw) return [...DEFAULT_SNIPPETS];
    const parsed: unknown = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [...DEFAULT_SNIPPETS];
    const strings = parsed.filter((item): item is string => typeof item === "string");
    return strings.length ? strings : [...DEFAULT_SNIPPETS];
  } catch {
    return [...DEFAULT_SNIPPETS];
  }
}

export function saveSnippets(list: string[]): void {
  try {
    localStorage.setItem(STORAGE_KEY, JSON.stringify(list));
  } catch {
    // ignore storage errors (private mode / quota)
  }
}
