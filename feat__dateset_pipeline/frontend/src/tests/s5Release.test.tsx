import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import { setCsrfToken } from "../api";
import { S5Release } from "../v13/S5Release";

afterEach(() => {
  setCsrfToken(null);
  vi.unstubAllGlobals();
});

function showPage() {
  const client = new QueryClient({defaultOptions: {queries: {retry: false}}});
  render(<QueryClientProvider client={client}><S5Release /></QueryClientProvider>);
}

it("兼容未升级后端的配置提示", async () => {
  const fetcher = vi.fn(() => Promise.resolve(Response.json({configured: false, items: []})));
  vi.stubGlobal("fetch", fetcher);
  showPage();
  expect(await screen.findByText("S5 尚未配置")).toBeInTheDocument();
  expect(fetcher).toHaveBeenCalledTimes(1);
});

it("内置模式无需外部配置即可检查，缺失索引时禁止提交", async () => {
  setCsrfToken("fixture-csrf");
  const user = userEvent.setup();
  const fetcher = vi.fn((url: string) => Promise.resolve(Response.json(url.endsWith("/review") ? {
    digest: "b".repeat(64), authorized: true,
    package: {
      "manifest.json": {version: "1.0.0", changelog: "首次收录"},
      "validation_report.json": {checked: 2, passed: 2, problems: ["尚未登记语料索引"]},
      "questions.jsonl": [{unit_id: "QA-D1-1", question: "测试问题"}],
      "provenance.jsonl": [{source_unit_id: "原题一"}], "gold.jsonl": [{answer_points: ["最终答案"]}],
    },
  } : {configured: false, native: true, items: [{
    id: "batch", batch_id: "B-TEST", status: "EXPORTED_FORMAL", unit_count: 1, snapshot_hash: "a".repeat(64),
  }]})));
  vi.stubGlobal("fetch", fetcher);
  showPage();
  await user.click(await screen.findByRole("button", {name: "生成六文件并检查"}));
  expect(await screen.findByText("尚未登记语料索引")).toBeVisible();
  await user.click(screen.getByText(/原题一 → QA-D1-1/));
  expect(screen.getByText(/最终答案/)).toBeVisible();
  expect(screen.queryByRole("button", {name:"签核并正式入库"})).not.toBeInTheDocument();
  expect(fetcher).toHaveBeenCalledTimes(2);
});

it("准备任务绑定正式快照，排队期间不显示文件或签核按钮状态为可用", async () => {
  setCsrfToken("fixture-csrf");
  const snapshot = "a".repeat(64);
  const submitted: unknown[] = [];
  const fetcher = vi.fn((url: string, opts: RequestInit = {}) => {
    if (opts.method === "POST") submitted.push(JSON.parse(String(opts.body)));
    const isJob = url.endsWith("/jobs");
    const body = isJob ? {items: submitted.length ? [
      {id: "job", operation: "prepare", state: "PENDING", result: {}},
    ] : []} : {configured: true, items: [{
      id: "handoff", batch_id: "B-2026-12-14-QAD1", status: "HANDOFF_SENT",
      snapshot_hash: snapshot, unit_count: 2,
    }]};
    return Promise.resolve(Response.json(body, {status: opts.method === "POST" ? 202 : 200}));
  });
  vi.stubGlobal("fetch", fetcher);
  showPage();
  const prepare = await screen.findByRole("button", {name: "生成六文件"});
  await userEvent.click(prepare);
  await waitFor(() => expect(submitted).toEqual([
    {operation: "prepare", snapshot_hash: snapshot, request_id: expect.any(String)},
  ]));
  expect(await screen.findByText(/已排队/)).toBeInTheDocument();
  expect(screen.queryByRole("link", {name: "questions.jsonl"})).not.toBeInTheDocument();
  expect(screen.getByRole("button", {name: "签核"})).toBeDisabled();
});
