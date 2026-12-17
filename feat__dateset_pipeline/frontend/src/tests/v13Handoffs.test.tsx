import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { V13Handoffs } from "../v13/Handoffs";

afterEach(()=>vi.unstubAllGlobals());
it("下载候选包不伪造发送或接收，只列服务端已封存文件",async()=>{
  const calls:string[]=[];
  vi.stubGlobal("fetch",vi.fn((url:string,init:RequestInit={})=>{
    calls.push(`${init.method??"GET"} ${url}`);
    return Promise.resolve(new Response(JSON.stringify(url.includes("/imports")?{items:[],total:0}:{items:[{id:"handoff-1",import_id:"import-1",mode:"demo",status:"DEMO_READY",external_status:"NOT_ALIGNED",manifest:{files:{"verified_annotations.jsonl":{sha256:"a".repeat(64),rows:12},"iaa_records.jsonl":{sha256:"b".repeat(64),rows:8}}},blocked_reasons:[]}],total:1}),{status:200}));
  }));
  render(<QueryClientProvider client={new QueryClient({defaultOptions:{queries:{retry:false}}})}><MemoryRouter><V13Handoffs canWrite/></MemoryRouter></QueryClientProvider>);
  expect(await screen.findByRole("link",{name:"verified_annotations.jsonl"})).toHaveAttribute("href","/api/s4/v2/handoffs/handoff-1/files/verified_annotations.jsonl");
  expect(screen.getByRole("link",{name:"下载交接清单"})).toHaveAttribute("href","/api/s4/v2/handoffs/handoff-1/files/s4_handoff_manifest.json");
  expect(screen.getByText("N条核实记录与n条IAA分别保存；下载不代表已发送或S5已接收。")).toBeInTheDocument();
  expect(calls.every(c=>c.startsWith("GET"))).toBe(true);
});

it("生成交接包进入持久job等待，不把202当READY",async()=>{
  const requests:{path:string;body:unknown}[]=[];
  vi.stubGlobal("fetch",vi.fn((url:string,init:RequestInit={})=>{
    if(init.method==="POST")requests.push({path:url,body:JSON.parse(String(init.body)) as unknown});
    const value=init.method==="POST"?{job_id:"job-1"}:url.includes("/jobs/")?{id:"job-1",state:"PENDING"}:url.includes("/imports")?{items:[{id:"import-1",batch_id:"生产批1"}],total:1}:{items:[],total:0};
    return Promise.resolve(new Response(JSON.stringify(value),{status:init.method==="POST"?202:200}));
  }));
  render(<QueryClientProvider client={new QueryClient({defaultOptions:{queries:{retry:false}}})}><MemoryRouter><V13Handoffs canWrite/></MemoryRouter></QueryClientProvider>);
  await screen.findByRole("option",{name:/生产批1/});
  await userEvent.selectOptions(screen.getByLabelText("交接来源批次"),"import-1");
  fireEvent.click(screen.getByRole("button",{name:"生成新版过程交接包"}));
  await waitFor(()=>expect(requests).toEqual([{path:"/api/s4/v2/handoffs",body:{import_id:"import-1"}}]));
  expect(await screen.findByText("后台任务：PENDING")).toBeInTheDocument();
});

function showHandoffs(canWrite = true) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><MemoryRouter><V13Handoffs canWrite={canWrite}/></MemoryRouter></QueryClientProvider>);
}

function jsonReply(value: unknown, status = 200) {
  return Promise.resolve(Response.json(value, { status }));
}

const primary = { id: "formal-1", batch_id: "本次交接", source_revision: "s3-r2", mode: "formal", status: "WAITING_VERIFICATION", unit_count: 7, blocked_reasons: [] };

it("正式包提交所选 S3 补充修订的来源 ID", async () => {
  const requests: unknown[] = [];
  vi.stubGlobal("fetch", vi.fn((url: string, init: RequestInit = {}) => {
    if (init.method === "POST") {
      requests.push({ path: url, body: JSON.parse(String(init.body)) as unknown });
      return jsonReply({ job_id: "formal-export" }, 202);
    }
    if (url.endsWith("/report")) return jsonReply({ N: 7, n: 3, verification_completed: 7, observation_completed: 3, content_ready: true, blockers: [], revision_queue:[{unit_id:"u",unit_index_id:"i",requires_s3:true,reasons:[],final_revision:"rev"}] });
    if (url.includes("/imports?")) return jsonReply({ items: [
      primary,
      { ...primary, id: "evidence-1", batch_id: "补证批次", source_revision: "s3-r3" },
      { ...primary, id: "demo-1", batch_id: "演示批次", mode: "demo" },
      { ...primary, id: "returned-1", batch_id: "退回批次", status: "RETURNED_TO_S2" },
    ], total: 4 });
    if (url.endsWith("/jobs/formal-export")) return jsonReply({ id: "formal-export", state: "PENDING" });
    return jsonReply({ items: [], total: 0 });
  }));
  const user = userEvent.setup();
  showHandoffs();
  await screen.findByRole("option", { name: /本次交接/ });
  await user.selectOptions(screen.getByLabelText("交接来源批次"), "formal-1");
  expect(await screen.findByText(/实质修订 · 需 S3 复验/)).toBeInTheDocument();
  expect(screen.getByRole("button",{name:"生成正式 S4→S5 交接包"})).toBeDisabled();
  await user.click(screen.getByRole("checkbox", { name: /补证批次.*s3-r3/ }));
  expect(screen.queryByRole("checkbox", { name: /本次交接|演示批次|退回批次/ })).not.toBeInTheDocument();
  const generate = screen.getByRole("button", { name: "生成正式 S4→S5 交接包" });
  await waitFor(() => expect(generate).toBeEnabled());
  await user.click(generate);
  await waitFor(() => expect(requests).toEqual([{
    path: "/api/s4/v2/handoffs", body: { import_id: "formal-1", s3_revalidation_import_ids: ["evidence-1"] },
  }]));
});

it("报告显示全量核实和观测未完成时禁止生成正式包", async () => {
  vi.stubGlobal("fetch", vi.fn((url: string) => {
    if (url.endsWith("/report")) return jsonReply({ N: 7, n: 3, verification_completed: 6, observation_completed: 2, content_ready: false, content_blockers: ["VERIFICATION_INCOMPLETE:1"] });
    if (url.includes("/imports?")) return jsonReply({ items: [primary], total: 1 });
    return jsonReply({ items: [], total: 0 });
  }));
  showHandoffs();
  await screen.findByRole("option", { name: /本次交接/ });
  await userEvent.selectOptions(screen.getByLabelText("交接来源批次"), "formal-1");
  expect(await screen.findByText("VERIFICATION_INCOMPLETE:1")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "生成正式 S4→S5 交接包" })).toBeDisabled();
});

it.each([true, false])("退回 S2 的来源保留独立的受控证据链接（写入权限 %s）", async (canWrite) => {
  const returned = { ...primary, id: "returned-1", batch_id: "已退回的批次", status: "RETURNED_TO_S2" };
  vi.stubGlobal("fetch", vi.fn((url: string) => jsonReply(url.includes("/imports?") ? { items: [returned], total: 1 } : { items: [], total: 0 })));
  showHandoffs(canWrite);
  await screen.findByRole("option", { name: /已退回的批次/ });
  await userEvent.selectOptions(screen.getByLabelText("交接来源批次"), "returned-1");
  expect(screen.getByRole("link", { name: "下载退回证据" })).toHaveAttribute("href", "/api/s4/v2/imports/returned-1/return-evidence");
  expect(screen.queryByRole("button", { name: /生成.*交接包/ })).not.toBeInTheDocument();
});

it("发送后转交 S5 签名回执并展示服务端登记的状态", async () => {
  const signature = "abcdef01".repeat(8);
  const receipt = {
    receipt_id: "s5-ack-24", status: "S5_ACK", snapshot_hash: "a".repeat(64),
    evidence_ref: "evidence:S5-4", checks: { original_vectors: true, field_counts: { m: 5 } },
  };
  const recorded: unknown[] = [];
  let status = "HANDOFF_SENT";
  vi.stubGlobal("fetch", vi.fn((url: string, init: RequestInit = {}) => {
    if (init.method === "POST") {
      recorded.push({ path: url, body: JSON.parse(String(init.body)) as unknown });
      status = "S5_ACK";
      return jsonReply({ status });
    }
    if (url.includes("/imports?")) return jsonReply({ items: [], total: 0 });
    const handoff = { id: "handoff-formal", import_id: "formal-1", mode: "formal", status, external_status: status, snapshot_hash: "a".repeat(64), manifest: { files: {} } };
    return jsonReply(url.includes("/handoffs?") ? { items: [handoff], total: 1 } : handoff);
  }));
  const user = userEvent.setup();
  showHandoffs();
  await user.click(await screen.findByText("登记 S5 签名回执"));
  fireEvent.change(screen.getByLabelText("S5 签名回执 JSON"), { target: { value: JSON.stringify({ receipt, signature }) } });
  await user.click(screen.getByRole("button", { name: "提交 S5 签名回执" }));
  await waitFor(() => expect(recorded).toEqual([{
    path: "/api/s4/v2/handoffs/handoff-formal/receipts/register", body: { receipt, signature },
  }]));
  expect(await screen.findByText(/接收方状态：.*S5_ACK/)).toBeInTheDocument();
  expect(screen.queryByText(/接收方状态：.*S5_ACCEPTED/)).not.toBeInTheDocument();
});

it("纯改级直接交接，运营无需勾选复验来源", async () => {
  const requests: unknown[]=[];
  vi.stubGlobal("fetch",vi.fn((url:string,init:RequestInit={})=>{
    if(init.method==="POST"){
      requests.push(JSON.parse(String(init.body)));
      return jsonReply({job_id:"direct"},202);
    }
    if(url.endsWith("/report"))return jsonReply({full_dual:true,N:2,n:2,verification_completed:2,paired_completed:2,content_ready:true,
      revision_queue:["EXPERT","DUAL_CONSENSUS"].map((grade_method,i)=>({unit_id:"u"+i,unit_index_id:"i"+i,reasons:[],final_revision:"rev",grade_method,requires_s3:false}))});
    if(url.includes("/imports?"))return jsonReply({items:[primary],total:1});
    if(url.endsWith("/jobs/direct"))return jsonReply({state:"PENDING"});
    return jsonReply({items:[],total:0});
  }));
  showHandoffs();
  await screen.findByRole("option",{name:/本次交接/});
  await userEvent.selectOptions(screen.getByLabelText("交接来源批次"),"formal-1");
  expect(await screen.findByText("专家裁定改级 · 直接交接")).toBeInTheDocument();
  expect(screen.getByText("双人一致改级 · 直接交接")).toBeInTheDocument();
  expect(screen.queryByText("补充 S3 正式复验来源")).toBeNull();
  expect(screen.queryByRole("link",{name:/下载需 S3/})).toBeNull();
  await userEvent.click(screen.getByRole("button",{name:"生成正式 S4→S5 交接包"}));
  await waitFor(()=>expect(requests).toEqual([{import_id:"formal-1"}]));
});
