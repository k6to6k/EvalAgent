import { useEffect, useState } from "react";
import { ClipboardCheck, ShieldCheck } from "lucide-react";
import { Badge, PageHeader, Panel } from "./components/Common";
import { APP_BASE_PATH } from "./api";

const examples = [
  { id: "QA-D1-DEMO-0001", title: "合成服务办理规则", question: "提交申请后，受理窗口应在几日内反馈？", excerpt: "教学示例：窗口应在收到完整申请材料后三个工作日内反馈。" },
  { id: "QA-D1-DEMO-0002", title: "合成材料补正指引", question: "申请材料不完整时，应如何补正？", excerpt: "教学示例：申请人可在线补正，也可携带材料到窗口补正。" },
];

type Example = (typeof examples)[number];

const keyPattern = /^[a-f0-9]{64}$/;
const draftUrl = `${APP_BASE_PATH}/api/s4-preview/draft`;

type Draft = { text: string; saved_at: string | null };

function initialKey(): string {
  return Array.from(crypto.getRandomValues(new Uint8Array(32)), (byte) =>
    byte.toString(16).padStart(2, "0"),
  ).join("");
}

async function requestDraft(operation: "load" | "save", task: string, key: string, text = "", signal?: AbortSignal): Promise<Draft> {
  const response = await fetch(draftUrl, {
    method: "POST",
    credentials: "omit",
    redirect: "error",
    headers: { "Content-Type": "text/plain;charset=UTF-8" },
    body: JSON.stringify({ operation, task, key, text }),
    signal,
  });
  if (!(response.headers.get("content-type") ?? "").includes("application/json"))
    throw new Error("预览网关没有返回草稿接口数据，未确认保存。");
  const data = await response.json();
  if (!response.ok) throw new Error(typeof data?.error === "string" ? data.error : "预览草稿服务暂不可用。");
  if (typeof data?.text !== "string" || (data.saved_at !== null && typeof data.saved_at !== "string"))
    throw new Error("草稿服务响应格式不正确。");
  return data;
}

function DraftEditor({ task, draftKey }: { task: string; draftKey: string }) {
  const [text, setText] = useState("");
  const [savedAt, setSavedAt] = useState<string | null>(null);
  const [state, setState] = useState<"loading" | "ready" | "saving" | "blocked">("loading");
  const [message, setMessage] = useState("");
  const [retry, setRetry] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    void requestDraft("load", task, draftKey, "", controller.signal).then((draft) => {
      if (controller.signal.aborted) return;
      setText(draft.text);
      setSavedAt(draft.saved_at);
      setState("ready");
      setMessage(draft.saved_at ? "已从后端读取草稿。" : "尚无已保存的草稿。");
    }).catch((failure: unknown) => {
      if (controller.signal.aborted) return;
      setState("blocked");
      setMessage(failure instanceof TypeError ? "预览框无法连接草稿接口。" : "未能从后端读取草稿。");
    });
    return () => controller.abort();
  }, [draftKey, task, retry]);

  async function save() {
    setState("saving");
    setMessage("");
    try {
      const draft = await requestDraft("save", task, draftKey, text);
      if (!draft.saved_at || draft.text !== text) throw new Error("未收到完整保存回执。");
      setSavedAt(draft.saved_at);
      setMessage("已保存到后端。");
    } catch {
      setMessage("未确认后端保存，请重试。输入未清空。");
    } finally {
      setState("ready");
    }
  }

  return (
    <Panel title="根据原文独立作答">
      <p>仅填写合成示例的答案，不要输入个人信息或正式材料。</p>
      <label>独立答案 / 拒答判断
        <textarea value={text} maxLength={2000} disabled={state !== "ready"} onChange={(event) => { setText(event.target.value); setMessage(""); }} />
      </label>
      <button className="button primary" type="button" disabled={state !== "ready" || !text.trim()} onClick={() => void save()}>保存预览草稿</button>
      {state === "blocked" && <button className="button" type="button" onClick={() => { setState("loading"); setRetry((value) => value + 1); }}>重新连接</button>}
      <p role="status">{state === "loading" ? "正在读取后端草稿…" : state === "saving" ? "正在保存…" : message}</p>
      {savedAt && <p className="muted tiny">上次后端保存：{new Date(savedAt).toLocaleString()}。刷新前请记下上方恢复码。</p>}
    </Panel>
  );
}

export function EmbeddedDemo() {
  const [selected, setSelected] = useState<Example | null>(null);
  const [draftKey, setDraftKey] = useState(initialKey);
  const [recovery, setRecovery] = useState("");

  return (
    <div className="app-shell">
      <aside className="sidebar">
        <div className="brand">
          <span className="brand-mark"><ShieldCheck size={25} /></span>
          <span>OpenKB<span className="brand-light"> / S4</span></span>
        </div>
        <div className="workspace-label">人工核实与质量观测</div>
        <nav aria-label="预览导航">
          <button className="nav-item active" type="button" onClick={() => setSelected(null)}>
            <ClipboardCheck size={19} />历史标注任务
          </button>
        </nav>
      </aside>
      <div className="main-layout">
        <header className="topbar">
          <div className="breadcrumb">评测作业 <span>/</span> <strong>S4 人工核实与质量观测</strong></div>
        </header>
        <main id="main-content" className="main-content">
          <p className="notice warm">合成数据 · 可保存演示草稿。不登录、不提交正式标注，不展示真实任务。</p>
          <details>
            <summary>跨预览窗口恢复草稿</summary>
            <p>刷新或重开预览前请记下恢复码，重开后用它从后端读取草稿。仅自己保管，不要分享。</p>
            <label>当前恢复码<input readOnly value={draftKey} autoComplete="off" /></label>
            <label>已有恢复码<input value={recovery} maxLength={64} autoComplete="off" onChange={(event) => setRecovery(event.target.value.trim())} /></label>
            <button className="button" type="button" disabled={!keyPattern.test(recovery)} onClick={() => { setSelected(null); setDraftKey(recovery); setRecovery(""); }}>使用恢复码</button>
          </details>
          {selected ? (
            <>
              <button className="button" type="button" onClick={() => setSelected(null)}>← 返回任务列表</button>
              <PageHeader eyebrow="ANNOTATION STUDIO" title="标注工作台" description={`${selected.id} · BLIND · 独立作答`} />
              <Panel title="题目与阅读范围"><p>{selected.question}</p></Panel>
              <Panel title="授权原文（合成示例）"><p><strong>{selected.title}</strong></p><p>{selected.excerpt}</p></Panel>
              <DraftEditor key={`${selected.id}:${draftKey}`} task={selected.id} draftKey={draftKey} />
            </>
          ) : (
            <>
              <PageHeader eyebrow="MY ASSIGNMENTS" title="我的标注任务" description="查看合成任务，了解双盲标注的独立作答环节。" />
              <Panel>
                <div className="table-scroll">
                  <table>
                    <thead><tr><th scope="col">评测单元</th><th scope="col">数据集</th><th scope="col">当前阶段</th><th scope="col">操作</th></tr></thead>
                    <tbody>{examples.map((example) => (
                      <tr key={example.id}>
                        <td className="mono">{example.id}</td><td>QA-D1</td><td><Badge value="BLIND" /></td>
                        <td><button className="button" type="button" onClick={() => setSelected(example)}>进入作业</button></td>
                      </tr>
                    ))}</tbody>
                  </table>
                </div>
              </Panel>
            </>
          )}
        </main>
      </div>
    </div>
  );
}
