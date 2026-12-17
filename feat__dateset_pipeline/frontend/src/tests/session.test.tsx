import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { App } from "../App";

afterEach(() => vi.unstubAllGlobals());
function mount(path = "/") {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[path]}>
        <App />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return client;
}
it("未登录只校验会话，不预加载批次、原文或统计", async () => {
  const fetcher = vi
    .fn()
    .mockResolvedValue(
      new Response(
        JSON.stringify({ error_code: "UNAUTHENTICATED", message: "请登录" }),
        { status: 401 },
      ),
    );
  vi.stubGlobal("fetch", fetcher);
  mount();
  expect(
    await screen.findByRole("button", { name: "登录工作台" }),
  ).toBeInTheDocument();
  expect(fetcher.mock.calls.map((call) => call[0])).toEqual([
    "/api/s4/v1/auth/me",
  ]);
});
it("旧版入口移除，旧候选可在当前接入页查找", async () => {
  const fetcher=vi.fn((url:string)=>{
    const path=url.split("?")[0];
    const data=path.endsWith("/auth/me")
      ? {user:{id:"lead",username:"lead",display_name:"运营",roles:["lead"],active:true},csrf_token:"token"}
      : path==="/api/s4/v2/imports"
        ? {items:[{id:"old",batch_id:"OLDER-001",source_revision:"r1",mode:"formal",full_dual:false,unit_count:1,status:"WAITING_VERIFICATION",blocked_reasons:[]}],total:1}
        : {items:[],total:0};
    return Promise.resolve(new Response(JSON.stringify(data)));
  });
  vi.stubGlobal("fetch",fetcher);
  mount();
  await userEvent.click(await screen.findByRole("link",{name:"新版候选接入"}));
  expect(await screen.findByText("OLDER-001")).toBeInTheDocument();
  expect(screen.queryByRole("link",{name:/历史记录|历史候选记录|历史双标批次/})).not.toBeInTheDocument();
  expect(fetcher.mock.calls.some(([url])=>url.includes("/v1/imports"))).toBe(false);
});
it("标注员直接访问账号管理被拒绝，不发出账号列表请求", async () => {
  const fetcher = vi.fn().mockImplementation(() =>
    Promise.resolve(
      new Response(
        JSON.stringify({
          user: {
            id: "a",
            username: "a",
            display_name: "标注员甲",
            person_id: "person-a",
            roles: ["annotator"],
            active: true,
          },
          csrf_token: "token-a",
        }),
        { status: 200 },
      ),
    ),
  );
  vi.stubGlobal("fetch", fetcher);
  mount("/users");
  expect(await screen.findByText("此账号无权访问该页面")).toBeInTheDocument();
  expect(
    fetcher.mock.calls.some((call) =>
      String(call[0]).split("?")[0].endsWith("/users"),
    ),
  ).toBe(false);
});
it("退出登录移除题目缓存并回到登录页", async () => {
  const fetcher = vi.fn().mockImplementation((path: string) =>
    Promise.resolve(
      new Response(
        JSON.stringify(
          path.endsWith("/auth/logout")
            ? {}
            : path.endsWith("/auth/me")
              ? {
                  user: {
                    id: "a",
                    username: "a",
                    display_name: "标注员甲",
                    person_id: "person-a",
                    roles: ["annotator"],
                    active: true,
                  },
                  csrf_token: "token-a",
                }
              : { items: [], total: 0 },
        ),
        { status: 200 },
      ),
    ),
  );
  vi.stubGlobal("fetch", fetcher);
  const client = mount("/tasks");
  await screen.findByText("标注员甲");
  client.setQueryData(["secret-material"], { question: "受控原文" });
  await userEvent.click(screen.getByRole("button", { name: "退出登录" }));
  expect(
    await screen.findByRole("button", { name: "登录工作台" }),
  ).toBeInTheDocument();
  expect(client.getQueryData(["secret-material"])).toBeUndefined();
});

it("S5 单角色进入专员首页，不请求 S4 作业或交接数据", async () => {
  const fetcher=vi.fn((url:string)=>Promise.resolve(Response.json(
    url.includes("/auth/me")
      ? {user:{id:"s5",username:"s5",display_name:"交接专员",roles:["s5"],active:true},csrf_token:"token"}
      : {items:[],total:0}
  )));
  vi.stubGlobal("fetch",fetcher);
  mount();
  expect(await screen.findByRole("heading",{name:"S5 交接专员"})).toBeInTheDocument();
  expect(screen.queryByRole("link",{name:"新版过程交接"})).toBeNull();
  expect(screen.queryByRole("link",{name:"我的核实任务"})).toBeNull();
  expect(fetcher.mock.calls.some(([url])=>/\/v2\/(handoffs|imports|me\/tasks)/.test(url))).toBe(false);
});
