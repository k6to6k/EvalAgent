import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { V13Imports, V13Tasks, V13ImportDetail, V13BatchDetail, V13Profiles } from "../v13/Pages";
import { V13TaskPage, V13Workspace } from "../v13/Workspace";
import { apiV2, listV2 } from "../v13/api";
import { setCsrfToken } from "../api";
import type { V13Task } from "../v13/types";

afterEach(()=>{vi.unstubAllGlobals();setCsrfToken(null);});
function mount(node:React.ReactNode,path="/",route="/") {
  render(<QueryClientProvider client={new QueryClient({defaultOptions:{queries:{retry:false}}})}><MemoryRouter initialEntries={[path]}><Routes><Route path={route} element={node}/></Routes></MemoryRouter></QueryClientProvider>);
}
function server(rows:Record<string,unknown>={}) {
  const calls:{path:string;method:string;body:Record<string,unknown>}[]=[];
  vi.stubGlobal("fetch",vi.fn((url:string,init:RequestInit={})=>{
    const path=url.split("?")[0],method=init.method??"GET",body=init.body?JSON.parse(String(init.body)) as Record<string,unknown>:{};
    calls.push({path,method,body});
    return Promise.resolve(new Response(JSON.stringify(method==="GET"?(rows[path]??{items:[],total:0}):{id:"created",version:1}),{status:200}));
  }));return calls;
}
const task:V13Task={id:"assign-1",batch_id:"batch-1",unit_id:"QA-D1-0001",dataset:"QA-D1",workflow_kind:"VERIFICATION",phase:"BLIND",status:"PENDING",content_revision:"a".repeat(64),profile_version:"s4-v1.3",manual_version:"manual-v1.3",material:{question:"合成问题",contexts:[{doc_id:"doc-1",text:"合成原文"}]},draft:null};

describe("v1.3 真实页面操作",()=>{
  it("v2客户端共享会话CSRF，但明确使用新版本路由",async()=>{
    const fetcher=vi.fn().mockResolvedValue(new Response("{}",{status:200}));vi.stubGlobal("fetch",fetcher);setCsrfToken("session-csrf");
    await apiV2("/imports",{method:"POST",body:{contract_version:"openkb.s3-s4.v2"}});
    expect(fetcher.mock.calls[0][0]).toBe("/api/s4/v2/imports");
    expect(new Headers(fetcher.mock.calls[0][1].headers).get("X-CSRF-Token")).toBe("session-csrf");
  });
  it("分页结果变化时拒绝假装展示完整记录",async()=>{
    vi.stubGlobal("fetch",vi.fn().mockResolvedValue(new Response(JSON.stringify({items:[],total:12}),{status:200})));
    await expect(listV2("/me/tasks")).rejects.toThrow("尚不完整");
  });
  it("导入明确提交v2包，不自动改写旧等级",async()=>{
    const calls=server();mount(<V13Imports canWrite/>);
    fireEvent.change(screen.getByLabelText("v1.3 候选包 JSON"),{target:{value:'{"contract_version":"openkb.s3-s4.v2","units":[]}'}});
    await userEvent.click(screen.getByRole("button",{name:"校验并接入候选"}));
    await waitFor(()=>expect(calls.some(c=>c.method==="POST"&&c.path==="/api/s4/v2/imports")).toBe(true));
    expect(calls.find(c=>c.method==="POST")?.body).toEqual({contract_version:"openkb.s3-s4.v2",units:[]});
  });
  it("我的任务按工作流请求批次入口",async()=>{
    const fetcher=vi.fn().mockImplementation(()=>Promise.resolve(new Response(JSON.stringify({items:[],total:0}),{status:200})));vi.stubGlobal("fetch",fetcher);mount(<V13Tasks/>);
    await userEvent.click(screen.getByRole("button",{name:"全量双标与历史观测"}));
    await waitFor(()=>expect(fetcher.mock.calls.some(c=>String(c[0]).includes("/me/task-batches?workflow_kind=OBSERVATION"))).toBe(true));
    expect(await screen.findByText("暂无可作业的批次")).toBeInTheDocument();
  });
  it("打开我的核实任务先显示批次，再按来源加载该批题目", async () => {
    const calls = server({
      "/api/s4/v2/me/task-batches": {items: [
        {import_id: "source-1", source_batch_id: "来源甲", source_revision: "r1", first_assigned_at: "2026-12-10T01:00:00Z", total_tasks: 1, open_tasks: 1},
        {import_id: "source-2", source_batch_id: "来源乙", source_revision: "r1", first_assigned_at: "2026-12-11T01:00:00Z", total_tasks: 1, open_tasks: 1},
      ], total: 2},
      "/api/s4/v2/me/tasks": {items: [{...task, import_id: "source-1", source_batch_id: "来源甲", source_revision: "r1"}], total: 1},
    });
    render(<QueryClientProvider client={new QueryClient({defaultOptions:{queries:{retry:false}}})}>
      <MemoryRouter initialEntries={["/v13/tasks"]}><Routes>
        <Route path="/v13/tasks" element={<V13Tasks/>}/>
        <Route path="/v13/tasks/batches/:importId" element={<V13Tasks/>}/>
      </Routes></MemoryRouter>
    </QueryClientProvider>);
    const first = await screen.findByRole("link", {name: /第 1 批.*来源甲/});
    expect(screen.getByRole("link", {name: /第 2 批.*来源乙/})).toBeInTheDocument();
    expect(screen.queryByText("QA-D1-0001")).not.toBeInTheDocument();
    expect(calls.some(call => call.path.endsWith("/me/tasks"))).toBe(false);
    await userEvent.click(first);
    expect(await screen.findByText("QA-D1-0001")).toBeInTheDocument();
    expect(screen.getByRole("link", {name: "进入作业"})).toHaveAttribute("href", "/v13/tasks/assign-1");
    expect(fetch).toHaveBeenCalledWith(expect.stringContaining("/me/tasks?import_id=source-1"), expect.anything());
  });
  it("当前任务配置从v2读取D4C和新版配额，不使用历史12集配置",async()=>{
    const calls=server({"/api/s4/v2/profiles":[{dataset:"QA-D4C",quota:100,kind:"qa",version:"s4-v1.3",manual_version:"manual-v1.3",formal_enabled:false,blocked_reasons:["POLICY_J1_C1_PENDING"]}]});
    mount(<V13Profiles/>);
    expect(await screen.findByText("QA-D4C")).toBeInTheDocument();
    expect(screen.getByText("POLICY_J1_C1_PENDING")).toBeInTheDocument();
    expect(calls.some(call=>call.path==="/api/s4/v1/profiles")).toBe(false);
  });
  it.each([true,false])("主核实在 randomUUID 可用=%s 时可进入并封存，且提交绑定冻结版本",async(hasRandomUUID)=>{
    if(!hasRandomUUID) {
      vi.stubGlobal("crypto",{getRandomValues:crypto.getRandomValues.bind(crypto)});
    }
    const calls=server();mount(<V13Workspace task={task}/>);
    expect(screen.getByText(/主核实：本人本单元/)).toBeInTheDocument();
    expect(screen.queryByLabelText("预期拒答")).not.toBeInTheDocument();
    await userEvent.type(screen.getByLabelText("新版独立判断"),"根据合成原文独立判断");
    await userEvent.type(screen.getByLabelText("新版独立理由"),"查阅授权原文");
    await userEvent.click(screen.getByRole("button",{name:"提交并封存独立判断"}));
    await waitFor(()=>expect(calls.some(c=>c.path.endsWith("/submit"))).toBe(true));
    const submit=vi.mocked(fetch).mock.calls.find(([url])=>String(url).endsWith("/submit"));
    expect(new Headers(submit?.[1]?.headers).get("Idempotency-Key")).toMatch(/^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/);
    expect(calls.find(c=>c.path.endsWith("/submit"))?.body).toEqual({phase:"BLIND",content_revision:task.content_revision,profile_version:task.profile_version,payload:{answer:"根据合成原文独立判断",reason:"查阅授权原文"}});
  });
  it("全量双标按本人封存立即开放复核，题目质量不预选",()=>{
    mount(<V13Workspace task={{...task,full_dual:true,workflow_kind:"OBSERVATION"}}/>);
    expect(screen.getByText(/本人封存后立即复核本题/)).toBeInTheDocument();
    expect(screen.getByLabelText(/题目质量/)).toHaveValue("");
    expect(screen.queryByText(/由运营统一开放/)).not.toBeInTheDocument();
  });
  it("历史抽样观测页面保留全批固定A/B屏障说明",()=>{
    mount(<V13Workspace task={{...task,workflow_kind:"OBSERVATION"}}/>);
    expect(screen.getByText(/固定A\/B完成本统计批全部独立判断后/)).toBeInTheDocument();
  });
  it("逐点、gold 和 ranking 都直接标注并高亮各自的原文选区", async () => {
    const calls = server();
    mount(<V13Workspace task={{
      ...task, phase: "REVIEW", status: "OPEN",
      material: {contexts: [
        {doc_id: "doc-1", text: "前😀甲乙后", version: "r1", sha256: "a".repeat(64)},
        {doc_id: "doc-2", text: "另一份授权原文"},
      ]},
      gold: {gold_doc_ids: ["doc-1"], ranking_annotations: [{doc_id: "doc-2", grade: 1}]},
      points: [{point_key: "P001", text: "第一个要点"}, {point_key: "P002", text: "第二个要点"}],
    }}/>);
    for (const [label, text, start, end, quote] of [
      ["P002 定位", "前😀甲乙后", 1, 4, "😀甲"],
      ["doc-1 证据定位", "前😀甲乙后", 4, 6, "乙后"],
      ["doc-2 证据定位", "另一份授权原文", 3, 5, "授权"],
    ] as const) {
      const editor = within(screen.getByRole("group", {name: label}));
      await userEvent.click(editor.getByText("在原文中标注"));
      const source = await editor.findByText(text, {selector: "pre"});
      expect(editor.queryByRole("spinbutton")).not.toBeInTheDocument();
      if (label !== "P002 定位") expect(editor.queryByRole("combobox")).not.toBeInTheDocument();
      const range = document.createRange();
      range.setStart(source.firstChild!, start);
      range.setEnd(source.firstChild!, end);
      window.getSelection()!.removeAllRanges();
      window.getSelection()!.addRange(range);
      fireEvent.mouseUp(source);
      expect(editor.getByText(quote, {selector: "mark"})).toBeVisible();
      expect(editor.getByText(quote, {selector: "blockquote"})).toBeVisible();
    }
    await userEvent.click(screen.getByRole("button", {name: "保存核实草稿"}));
    await waitFor(() => expect(calls.find(call => call.method === "PATCH")?.body.payload).toEqual(
      expect.objectContaining({
        point_evidence: {
          P001: [],
          P002: [{doc_id: "doc-1", context_version: "r1", context_sha256: "a".repeat(64), start: 1, end: 3, quote: "😀甲"}],
        },
        evidence_assessments: {
          "doc-1": expect.objectContaining({intent: "KEEP_GOLD", locators: [
            {doc_id: "doc-1", context_version: "r1", context_sha256: "a".repeat(64), start: 3, end: 5, quote: "乙后"},
          ]}),
          "doc-2": expect.objectContaining({intent: "KEEP_RANKING", locators: [
            {doc_id: "doc-2", start: 3, end: 5, quote: "授权"},
          ]}),
        },
      }),
    ));
  });
  it("已封存复核可从本人原答案开始修改，取消时恢复原值", async () => {
    const path = "/api/s4/v2/assignments/assign-1";
    const submission = {reason: "已封存理由", verdict: "NEEDS_REVISION", issues: ["已有问题记录"],
      expected_refusal: false, expected_refusal_reason: "原文可答"};
    const assignment = {...task, phase: "REVIEW", status: "SEALED", own_submission: submission,
      own_submission_id: "review-1", own_submission_version: 1, review_edit_block: null};
    const rows = {[path]: assignment};
    const calls = server(rows);
    mount(<V13TaskPage/>, "/v13/tasks/assign-1", "/v13/tasks/:id");
    expect(await screen.findByLabelText("核实说明")).toBeDisabled();
    await userEvent.click(screen.getByRole("button", {name: "修改复核作答"}));
    expect(screen.getByLabelText("核实说明")).toHaveValue("已封存理由");
    fireEvent.change(screen.getByLabelText("核实说明"), {target: {value: "尚未提交"}});
    await userEvent.click(screen.getByRole("button", {name: "取消修改"}));
    expect(screen.getByLabelText("核实说明")).toHaveValue("已封存理由");

    await userEvent.click(screen.getByRole("button", {name: "修改复核作答"}));
    fireEvent.change(screen.getByLabelText("核实说明"), {target: {value: "修正后的理由"}});
    rows[path] = {...assignment, own_submission_id: "review-2", own_submission_version: 2,
      own_submission: {...submission, reason: "修正后的理由"}};
    await userEvent.click(screen.getByRole("button", {name: "提交修改并重新封存"}));
    expect(await screen.findByText("修改已提交并重新封存。")).toBeInTheDocument();
    expect(screen.getByLabelText("核实说明")).toBeDisabled();
    expect(calls.find(call => call.path === path + "/submit")?.body).toEqual(expect.objectContaining({
      base_submission_id: "review-1", phase: "REVIEW",
      payload: expect.objectContaining({reason: "修正后的理由", issues: ["已有问题记录"]}),
    }));
  });
  it("观测封存后只展示锁定原因", async () => {
    server({"/api/s4/v2/assignments/assign-1": {
      ...task, workflow_kind: "OBSERVATION", phase: "REVIEW", status: "SEALED", own_submission_id: "review-1",
      review_edit_block: "本批观测结果已封存，复核记录已锁定。",
    }});
    mount(<V13TaskPage/>, "/v13/tasks/assign-1", "/v13/tasks/:id");
    expect(await screen.findByText("本批观测结果已封存，复核记录已锁定。")).toBeInTheDocument();
    expect(screen.queryByRole("button", {name: "修改复核作答"})).not.toBeInTheDocument();
    expect(screen.getByLabelText("核实说明")).toBeDisabled();
  });
  it("封存后可直接进入同一计划的下一题", async () => {
    const assignment = {...task, status: "OPEN"};
    const next = {...assignment, id: "assign-2", unit_id: "QA-D1-0002"};
    const nextPath = "/api/s4/v2/assignments/assign-1/next";
    const calls = server({
      "/api/s4/v2/assignments/assign-1": assignment,
      [nextPath]: {assignment_id: next.id},
      "/api/s4/v2/assignments/assign-2": next,
    });
    mount(<V13TaskPage/>, "/v13/tasks/assign-1", "/v13/tasks/:id");
    const answer = await screen.findByLabelText("新版独立判断");
    expect(screen.queryByRole("button", {name: "进入下一题"})).not.toBeInTheDocument();
    fireEvent.change(answer, {target: {value: "独立答案"}});
    fireEvent.change(screen.getByLabelText("新版独立理由"), {target: {value: "授权原文支持"}});
    await userEvent.click(screen.getByRole("button", {name: "提交并封存独立判断"}));
    const nextButton = await screen.findByRole("button", {name: "进入下一题"});
    const lookupCount = calls.filter(call => call.path === nextPath).length;
    await userEvent.click(nextButton);
    expect(await screen.findByText(next.unit_id)).toBeInTheDocument();
    expect(calls.filter(call => call.path === nextPath)).toHaveLength(lookupCount + 1);
    expect(screen.getByLabelText("新版独立判断")).toHaveValue("");
  });
  it("下一题在点击前被暂停时留在当前题并提示", async () => {
    const nextAssignment = {assignment_id: "assign-2" as string | null};
    const calls = server({
      "/api/s4/v2/assignments/assign-1": {...task, status: "SEALED"},
      "/api/s4/v2/assignments/assign-1/next": nextAssignment,
    });
    mount(<V13TaskPage/>, "/v13/tasks/assign-1", "/v13/tasks/:id");
    const button = await screen.findByRole("button", {name: "进入下一题"});
    nextAssignment.assignment_id = null;
    await userEvent.click(button);
    expect(await screen.findByText("本计划暂无其他可作业题目。")).toBeInTheDocument();
    expect(screen.getByText(task.unit_id)).toBeInTheDocument();
    expect(calls.some(call => call.path === "/api/s4/v2/assignments/assign-2")).toBe(false);
  });
  it("D6独立阶段使用片段实体编辑器，提交本人标注而非预标",async()=>{
    const calls=server();mount(<V13Workspace task={{...task,dataset:"QA-D6",material:{text:"甲😀乙",contexts:[]},vocabulary:{entity_types:["PERSON","OTHER"],relation_types:["OTHER_REL"],version:"fixture-v1",sha256:"a".repeat(64)}}}/>);
    const source=screen.getByLabelText("抽取片段原文");
    fireEvent.select(source,{target:{selectionStart:0,selectionEnd:1}});
    await userEvent.click(screen.getByRole("button",{name:"添加选中实体"}));
    await userEvent.type(screen.getByLabelText("新版独立判断"),"片段包含人物甲");
    await userEvent.type(screen.getByLabelText("新版独立理由"),"按原文跨度核查");
    await userEvent.click(screen.getByRole("button",{name:"提交并封存独立判断"}));
    await waitFor(()=>expect(calls.some(c=>c.path.endsWith("/submit"))).toBe(true));
    const payload=calls.find(c=>c.path.endsWith("/submit"))?.body.payload as {extraction:{gold_entities:unknown[]}};
    expect(payload.extraction.gold_entities).toEqual([expect.objectContaining({name:"甲",span:{start:0,end:1},type:"PERSON"})]);
  });
  it("QA-D5核实阶段可查冻结关键事实，独立阶段不显示草案关联材料",()=>{
    server();const {unmount}=render(<QueryClientProvider client={new QueryClient()}><MemoryRouter><V13Workspace task={{...task,dataset:"QA-D5",phase:"REVIEW",material:{...task.material,key_facts:["锚点事实一","锚点事实二","锚点事实三"]},gold:{answer_points:[]}}}/></MemoryRouter></QueryClientProvider>);
    expect(screen.getByText(/锚点事实一/)).toBeInTheDocument();
    unmount();mount(<V13Workspace task={task}/>);
    expect(screen.queryByText("草案关联材料（核实阶段）")).not.toBeInTheDocument();
  });
  it("D6核实阶段分别显示本人独立结果与冻结预标，不把预标自动当本人标注",()=>{
    server();mount(<V13Workspace task={{...task,dataset:"QA-D6",phase:"REVIEW",material:{text:"甲乙",contexts:[]},own_blind:{answer:"本人独立判断",extraction:{gold_entities:[{entity_id:"own-e1",name:"甲",type:"OTHER",span:{start:0,end:1}}],gold_relations:[]}},gold:{gold_entities:[{entity_id:"model-e1",name:"模型预标乙",type:"OTHER",span:{start:1,end:2}}],gold_relations:[]}}}/>);
    expect(screen.getByText("冻结模型预标（仅核实阶段）")).toBeInTheDocument();
    expect(screen.getByText(/模型预标乙/)).toBeInTheDocument();
    expect(screen.getByRole("button",{name:"删除实体 own-e1"})).toBeDisabled();
    expect(screen.queryByRole("button",{name:"删除实体 model-e1"})).not.toBeInTheDocument();
  });
  it("D6缺词表不能签通过，但能按专项字段封存需要修订的真实问题",async()=>{
    const calls=server();mount(<V13Workspace task={{...task,dataset:"QA-D6",phase:"REVIEW",material:{text:"甲乙",contexts:[]},gold:{gold_entities:[],gold_relations:[]}}}/>);
    await userEvent.selectOptions(screen.getByLabelText("专项核实结论"),"VERIFIED");
    fireEvent.change(screen.getByLabelText("专项核实说明"),{target:{value:"材料缺少已登记词表"}});
    await userEvent.click(screen.getByRole("button",{name:"提交并封存专项核实"}));
    expect(calls.some(call=>call.path.endsWith("/submit"))).toBe(false);
    expect(screen.getByText(/D6完整词表未登记时不能提交核实通过/)).toBeInTheDocument();
    await userEvent.selectOptions(screen.getByLabelText("专项核实结论"),"NEEDS_REVISION");
    for(const name of ["entity_spans","entity_types","relation_links"]){
      await userEvent.selectOptions(screen.getByLabelText(`${name} 判断`),"issue");
      fireEvent.change(screen.getByLabelText(`${name} 理由`),{target:{value:"等待规范词表与坐标复核"}});
    }
    await userEvent.click(screen.getByRole("button",{name:"保存专项草稿"}));
    expect(await screen.findByText("专项草稿已保存。")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button",{name:"提交并封存专项核实"}));
    await waitFor(()=>expect(calls.some(call=>call.path.endsWith("/submit"))).toBe(true));
    expect(calls.find(call=>call.path.endsWith("/submit"))?.body.payload).toEqual(expect.objectContaining({verdict:"NEEDS_REVISION",extraction:{gold_entities:[],gold_relations:[]},specialized_review:{entity_spans:expect.objectContaining({observation:"issue"}),entity_types:expect.objectContaining({observation:"issue"}),relation_links:expect.objectContaining({observation:"issue"})}}));
  });
  it("创建主核实计划传多人员与N范围而不是A/B观测参数",async()=>{
    const calls=server({"/api/s4/v2/imports/import-1":{id:"import-1",batch_id:"B1",units:[{unit_id:"QA-D1-0001",dataset:"QA-D1",difficulty:"easy"}]},"/api/s4/v2/imports/import-1/report":{N:12,verified_count:8,n:8},"/api/s4/v1/users":{items:[{id:"one",person_id:"real-one",display_name:"核实甲",roles:["annotator"],active:true}],total:1}});
    mount(<V13ImportDetail canWrite/>,"/v13/imports/import-1","/v13/imports/:id");
    await userEvent.click(await screen.findByRole("checkbox"));
    await userEvent.click(screen.getByRole("button",{name:"创建全量核实计划"}));
    await waitFor(()=>expect(calls.some(c=>c.method==="POST")).toBe(true));
    expect(calls.find(c=>c.method==="POST")?.body).toEqual({import_id:"import-1",dataset:"QA-D1",assignee_ids:["one"],manual_version:"manual-v1.3",profile_version:"s4-v1.3"});
  });
  it("按题号指定人员，覆盖全批后无需勾选自动分配人员", async () => {
    const calls = server({
      "/api/s4/v2/imports/import-1": {
        id: "import-1", batch_id: "B1",
        units: [
          { unit_id: "QA-D1-0001", dataset: "QA-D1", difficulty: "easy" },
          { unit_id: "QA-D1-0002", dataset: "QA-D1", difficulty: "hard" },
        ],
      },
      "/api/s4/v1/users": {
        items: [
          { id: "one", person_id: "p-one", display_name: "核实甲", roles: ["annotator"], active: true },
          { id: "two", person_id: "p-two", display_name: "核实乙", roles: ["annotator"], active: true },
        ], total: 2,
      },
    });
    mount(<V13ImportDetail canWrite/>, "/v13/imports/import-1", "/v13/imports/:id");
    const create = await screen.findByRole("button", { name: "创建全量核实计划" });
    expect(create).toBeDisabled();
    await userEvent.click(await screen.findByText("逐题指定核实员"));
    await userEvent.type(screen.getByLabelText("按题号搜索"), "0002");
    expect(screen.queryByLabelText("QA-D1-0001 核实员")).not.toBeInTheDocument();
    await userEvent.selectOptions(screen.getByLabelText("QA-D1-0002 核实员"), "one");
    expect(create).toBeDisabled();
    await userEvent.clear(screen.getByLabelText("按题号搜索"));
    await userEvent.selectOptions(screen.getByLabelText("QA-D1-0001 核实员"), "two");
    await userEvent.click(create);
    await waitFor(() => expect(calls.find(c => c.method === "POST")?.body).toMatchObject({
      assignee_ids: [], unit_assignees: { "QA-D1-0001": "two", "QA-D1-0002": "one" },
    }));
  });
  it("全量双标只派发 A/B，不显示抽样和单人分配",async()=>{
    const calls=server({
      "/api/s4/v2/imports/import-1": {id:"import-1",full_dual:true,units:[{unit_id:"q",dataset:"QA-D1"}]},
      "/api/s4/v1/users": {items:["one","two"].map(id=>({id,person_id:id,display_name:id,roles:["annotator"],active:true})),total:2},
      "/api/s4/v2/imports/import-1/assignment-eligibility": {items:["one","two"].map(id=>({id,person_id:id,display_name:id,eligible:true,reasons:[]})),total:2},
    });
    mount(<V13ImportDetail canWrite/>,"/v13/imports/import-1","/v13/imports/:id");
    const create=await screen.findByRole("button",{name:"创建全量双标计划"});
    expect(screen.queryByLabelText("计划类型")).toBeNull();
    expect(screen.queryByLabelText("观测随机种子")).toBeNull();
    await screen.findAllByText(/one · one/);
    await userEvent.selectOptions(screen.getByLabelText("观测员A"), "one");
    expect(create).toBeDisabled();
    await userEvent.selectOptions(screen.getByLabelText("观测员B"), "two");
    await userEvent.click(create);
    await waitFor(()=>expect(calls.find(c=>c.method==="POST")?.body).toMatchObject({annotator_a:"one",annotator_b:"two"}));
  });
  it("观测员下拉只列可分配人员，不可分配者单独展示原因",async()=>{
    server({
      "/api/s4/v2/imports/import-1": {id:"import-1",full_dual:true,units:[{unit_id:"q",dataset:"QA-D1"}]},
      "/api/s4/v1/users": {items:["one","two"].map(id=>({id,person_id:id,display_name:id,roles:["annotator"],active:true})),total:2},
      "/api/s4/v2/imports/import-1/assignment-eligibility": {items:[
        {id:"one",person_id:"one",display_name:"核实甲",eligible:true,reasons:[]},
        {id:"two",person_id:"two",display_name:"核实乙",eligible:false,reasons:["该人员已接触同族草案，不能作为首次独立作答人员"]},
      ],total:2},
    });
    mount(<V13ImportDetail canWrite/>,"/v13/imports/import-1","/v13/imports/:id");
    await screen.findByRole("button",{name:"创建全量双标计划"});
    expect(within(screen.getByLabelText("观测员A")).queryByRole("option",{name:/核实甲/})).not.toBeNull();
    expect(within(screen.getByLabelText("观测员A")).queryByRole("option",{name:/核实乙/})).toBeNull();
    expect(await screen.findByText("不可分配人员 · 1 人")).toBeInTheDocument();
    expect(screen.getByText(/该人员已接触同族草案，不能作为首次独立作答人员/)).toBeInTheDocument();
  });
  it("单一类别一致仅通过一致性检查",async()=>{
    server({"/api/s4/v2/batches/batch-1":{id:"batch-1",dataset:"QA-D1",workflow_kind:"OBSERVATION",state:"OBSERVED",selected_ids:["q"],sample_ledger:{algorithm_version:"full-dual-cohen-gate.v1"},quality:{kappa:null,action:"PERFECT_SINGLE_CLASS",single_class:"wrong"}}});
    mount(<V13BatchDetail canWrite/>,"/v13/batches/batch-1","/v13/batches/:id");
    expect(await screen.findByText(/双方全部判为错误.*相关题目须退回/)).toBeInTheDocument();
    expect(screen.queryByText("扩样记录")).toBeNull();
  });
  it("观测开放与复算走两个独立端点，原κ不作为自动通过",async()=>{
    const calls=server({"/api/s4/v2/batches/batch-1":{id:"batch-1",import_id:"import-1",dataset:"QA-D1",workflow_kind:"OBSERVATION",state:"BLIND_OPEN",selected_ids:["QA-D1-0001"],blind_submitted:1,review_submitted:0,verification_completed:0,blocked_reasons:[],quality:{kappa:null,status:"UNDEFINED"}}});
    mount(<V13BatchDetail canWrite/>,"/v13/batches/batch-1","/v13/batches/:id");
    await userEvent.click(await screen.findByRole("button",{name:"核对全批独立封存并开放复核"}));
    await waitFor(()=>expect(calls.some(c=>c.path.endsWith("/release-review"))).toBe(true));
    await userEvent.click(screen.getByRole("button",{name:"复算原始观测"}));
    await waitFor(()=>expect(calls.some(c=>c.path.endsWith("/observe"))).toBe(true));
    expect(screen.getByText("原κ：未定义")).toBeInTheDocument();
  });
  it("计划详情的下载入口绑定当前计划的分派进度报告", async () => {
    server({"/api/s4/v2/batches/plan-1": {
      id:"plan-1", import_id:"source-1", dataset:"QA-D1", workflow_kind:"VERIFICATION", state:"VERIFY_OPEN",
      selected_ids:["QA-D1-0001"], blind_submitted:1, review_submitted:0, verification_completed:0,
    }});
    mount(<V13BatchDetail canWrite={false}/>, "/v13/batches/plan-1", "/v13/batches/:id");
    const link = await screen.findByRole("link", {name:"下载分派进度报告"});
    expect(link).toHaveAttribute("href", "/api/s4/v2/batches/plan-1/assignment-report");
    expect(link).toHaveAttribute("download");
  });
  it("运营确认后删除当前计划，读权限页面没有删除操作", async () => {
    const calls = server({"/api/s4/v2/batches/plan-1": {
      id: "plan-1", import_id: "source-1", dataset: "QA-D1", workflow_kind: "VERIFICATION",
      state: "BLIND_OPEN", selected_ids: ["QA-D1-0001"],
    }});
    const client = new QueryClient({defaultOptions: {queries: {retry: false}}});
    const {rerender} = render(<QueryClientProvider client={client}><MemoryRouter initialEntries={["/v13/batches/plan-1"]}>
      <Routes><Route path="/v13/batches/:id" element={<V13BatchDetail canWrite={false}/>}/></Routes>
    </MemoryRouter></QueryClientProvider>);
    await screen.findByText("QA-D1 · 全量核实");
    expect(screen.queryByRole("button", {name: "删除计划"})).not.toBeInTheDocument();
    rerender(<QueryClientProvider client={client}><MemoryRouter initialEntries={["/v13/batches/plan-1"]}>
      <Routes>
        <Route path="/v13/batches/:id" element={<V13BatchDetail canWrite/>}/>
        <Route path="/v13/batches" element={<p>计划列表</p>}/>
      </Routes>
    </MemoryRouter></QueryClientProvider>);
    await userEvent.click(screen.getByRole("button", {name: "删除计划"}));
    expect(calls.some(call => call.method === "DELETE")).toBe(false);
    await userEvent.click(screen.getByRole("button", {name: "确认删除计划"}));
    expect(await screen.findByText("计划列表")).toBeInTheDocument();
    expect(calls).toContainEqual({path: "/api/s4/v2/batches/plan-1", method: "DELETE", body: {}});
  });
  it.each([
    {code: "PLAN_CANCELLED", status: 410, notice: /本题已撤下/},
    {code: "TASK_PAUSED", status: 409, notice: /运营已暂停/},
  ])("作业不可用时，已打开的表单收起并显示 $code 提示", async ({code, status, notice}) => {
    const client = new QueryClient({defaultOptions: {queries: {retry: false}}});
    let cancelled = false;
    const fetcher = vi.fn((url: string) => Promise.resolve(url.endsWith("/availability")
      ? cancelled ? new Response(JSON.stringify({error_code: code}), {status})
        : new Response(null, {status: 204})
      : new Response(JSON.stringify({...task, status: "OPEN", active: true}), {status: 200})));
    vi.stubGlobal("fetch", fetcher);
    render(<QueryClientProvider client={client}><MemoryRouter initialEntries={["/v13/tasks/assign-1"]}>
      <Routes><Route path="/v13/tasks/:id" element={<V13TaskPage/>}/></Routes>
    </MemoryRouter></QueryClientProvider>);
    expect(await screen.findByRole("button", {name: "提交并封存独立判断"})).toBeInTheDocument();
    await waitFor(() => expect(fetcher.mock.calls.some(([url]) => url.endsWith("/availability"))).toBe(true));
    cancelled = true;
    await client.invalidateQueries({queryKey: ["v13", "availability", "assign-1"]});
    expect(await screen.findByText(notice)).toBeInTheDocument();
    expect(screen.queryByRole("button", {name: "提交并封存独立判断"})).not.toBeInTheDocument();
  });
  it("退回 S2 的计划仍可暂停作业", async () => {
    const calls = server({"/api/s4/v2/batches/plan-1": {
      id: "plan-1", import_id: "source-1", dataset: "QA-D1", workflow_kind: "OBSERVATION",
      state: "RETURNED_TO_S2", selected_ids: ["QA-D1-0001"], tasks_paused_at: null,
    }});
    mount(<V13BatchDetail canWrite/>, "/v13/batches/plan-1", "/v13/batches/:id");
    await userEvent.click(await screen.findByRole("button", {name: "暂停计划作业"}));
    await waitFor(() => expect(calls).toContainEqual({
      path: "/api/s4/v2/batches/plan-1/task-pause", method: "PUT", body: {paused: true},
    }));
    expect(screen.queryByRole("button", {name: "删除计划"})).not.toBeInTheDocument();
  });
  it("终态批次不再提供复核开放与原始观测复算，改提示走新轮或扩样",async()=>{
    for(const state of ["RETURNED_TO_S2","OBSERVED","CANCELLED","SUPERSEDED"]){
      server({"/api/s4/v2/batches/batch-1":{id:"batch-1",import_id:"import-1",dataset:"QA-D1",workflow_kind:"OBSERVATION",state,selected_ids:["QA-D1-0001"],blind_submitted:2,review_submitted:2,verification_completed:0,blocked_reasons:[],quality:{kappa:0.25,action:"RETURN_TO_S2"}}});
      const {unmount}=render(<QueryClientProvider client={new QueryClient({defaultOptions:{queries:{retry:false}}})}><MemoryRouter initialEntries={["/v13/batches/batch-1"]}><Routes><Route path="/v13/batches/:id" element={<V13BatchDetail canWrite/>}/></Routes></MemoryRouter></QueryClientProvider>);
      expect(await screen.findByText(new RegExp(`本批已进入终态（${state}）`))).toBeInTheDocument();
      expect(screen.queryByRole("button",{name:"核对全批独立封存并开放复核"})).not.toBeInTheDocument();
      expect(screen.queryByRole("button",{name:"复算原始观测"})).not.toBeInTheDocument();
      unmount();
    }
  });
  it("非终态的观测批仍保留两个推进按钮",async()=>{
    server({"/api/s4/v2/batches/batch-1":{id:"batch-1",import_id:"import-1",dataset:"QA-D1",workflow_kind:"OBSERVATION",state:"REVIEW_OPEN",selected_ids:["QA-D1-0001"],blind_submitted:2,review_submitted:0,verification_completed:0,blocked_reasons:[],quality:null}});
    mount(<V13BatchDetail canWrite/>,"/v13/batches/batch-1","/v13/batches/:id");
    expect(await screen.findByRole("button",{name:"核对全批独立封存并开放复核"})).toBeInTheDocument();
    expect(screen.getByRole("button",{name:"复算原始观测"})).toBeInTheDocument();
    expect(screen.queryByText(/本批已进入终态/)).not.toBeInTheDocument();
  });
  it("复算成功后面板显示 κ 与动作，不静默无反馈",async()=>{
    vi.stubGlobal("fetch",vi.fn((url:string)=>{
      const path=url.split("?")[0];
      if(path.endsWith("/observe"))return Promise.resolve(new Response(JSON.stringify({kappa:0.25,po:0.5,pe:0.3333,n:6,action:"RETURN_TO_S2",reason:null}),{status:200}));
      return Promise.resolve(new Response(JSON.stringify(path==="/api/s4/v2/batches/batch-1"?{id:"batch-1",import_id:"import-1",dataset:"QA-D1",workflow_kind:"OBSERVATION",state:"REVIEW_OPEN",selected_ids:["QA-D1-0001"],blind_submitted:2,review_submitted:2,verification_completed:0,blocked_reasons:[],quality:null}:{items:[],total:0}),{status:200}));
    }));
    mount(<V13BatchDetail canWrite/>,"/v13/batches/batch-1","/v13/batches/:id");
    await userEvent.click(await screen.findByRole("button",{name:"复算原始观测"}));
    const notice=await screen.findByRole("status");
    expect(notice).toHaveTextContent("原始观测已复算并封存：κ=0.25，动作=RETURN_TO_S2");
    expect(notice).toHaveTextContent(/po=0\.5 pe=0\.3333，n=6/);
  });
  it("复算失败时显示错误码与请求标识",async()=>{
    vi.stubGlobal("fetch",vi.fn((url:string)=>{
      const path=url.split("?")[0];
      if(path.endsWith("/observe"))return Promise.resolve(new Response(JSON.stringify({error_code:"OBSERVATION_PAIRS_INCOMPLETE",message:"全部同版本A/B复核完成后才生成正式原始观测",request_id:"req-abc123"}),{status:409}));
      return Promise.resolve(new Response(JSON.stringify(path==="/api/s4/v2/batches/batch-1"?{id:"batch-1",import_id:"import-1",dataset:"QA-D1",workflow_kind:"OBSERVATION",state:"REVIEW_OPEN",selected_ids:["QA-D1-0001"],blind_submitted:2,review_submitted:1,verification_completed:0,blocked_reasons:[],quality:null}:{items:[],total:0}),{status:200}));
    }));
    mount(<V13BatchDetail canWrite/>,"/v13/batches/batch-1","/v13/batches/:id");
    await userEvent.click(await screen.findByRole("button",{name:"复算原始观测"}));
    const alert=await screen.findByRole("alert");
    expect(alert).toHaveTextContent("操作未完成：全部同版本A/B复核完成后才生成正式原始观测");
    expect(alert).toHaveTextContent("OBSERVATION_PAIRS_INCOMPLETE");
    expect(alert).toHaveTextContent("请求标识 req-abc123");
  });
  it("复核释放成功也有明确提示",async()=>{
    vi.stubGlobal("fetch",vi.fn((url:string)=>{
      const path=url.split("?")[0];
      if(path.endsWith("/release-review"))return Promise.resolve(new Response(JSON.stringify({id:"batch-1",state:"REVIEW_OPEN"}),{status:200}));
      return Promise.resolve(new Response(JSON.stringify(path==="/api/s4/v2/batches/batch-1"?{id:"batch-1",import_id:"import-1",dataset:"QA-D1",workflow_kind:"OBSERVATION",state:"BLIND_OPEN",selected_ids:["QA-D1-0001"],blind_submitted:2,review_submitted:0,verification_completed:0,blocked_reasons:[],quality:null}:{items:[],total:0}),{status:200}));
    }));
    mount(<V13BatchDetail canWrite/>,"/v13/batches/batch-1","/v13/batches/:id");
    await userEvent.click(await screen.findByRole("button",{name:"核对全批独立封存并开放复核"}));
    expect(await screen.findByRole("status")).toHaveTextContent("已开启比对复核");
  });
  it("证据 JSON 非法时不发请求并提示修正",async()=>{
    const calls=server({"/api/s4/v2/batches/batch-1":{id:"batch-1",import_id:"import-1",dataset:"QA-D1",workflow_kind:"OBSERVATION",state:"BLIND_OPEN",selected_ids:["QA-D1-0001"],blind_submitted:2,review_submitted:0,verification_completed:0,blocked_reasons:[],quality:null}});
    mount(<V13BatchDetail canWrite/>,"/v13/batches/batch-1","/v13/batches/:id");
    fireEvent.change(await screen.findByLabelText("动作理由"),{target:{value:"合成理由"}});
    fireEvent.change(screen.getByLabelText("受控证据 JSON"),{target:{value:"{oops"}});
    await userEvent.click(screen.getByRole("button",{name:"登记实际质量动作"}));
    expect(screen.getByRole("alert")).toHaveTextContent("受控证据不是合法 JSON");
    expect(calls.some(c=>c.path.endsWith("/quality-actions"))).toBe(false);
  });
});


it("运营可从已转入来源按原分配接续，并看到原核实数量",async()=>{
  const calls=server({
    "/api/s4/v2/imports/source-1":{id:"source-1",batch_id:"旧批",source_revision:"r1",mode:"formal",
      full_dual:true,original_primary_count:45,original_complete_count:44,unit_count:45,
      units:[{unit_id:"QA-D1-1",dataset:"QA-D1"}]},
    "/api/s4/v2/imports/source-1/report":{N:45,n:0,full_dual:true,paired_completed:0,groups:[]},
  });
  mount(<V13ImportDetail canWrite/>,"/v13/imports/source-1","/v13/imports/:id");
  expect(await screen.findByText(/原单人分派 45 题，其中已封存 44 题/)).toBeInTheDocument();
  await userEvent.click(screen.getByRole("button",{name:"按原分配安排另一人"}));
  await waitFor(()=>expect(calls).toContainEqual({
    path:"/api/s4/v2/imports/source-1/resume-original-pairs",method:"POST",body:{},
  }));
});
