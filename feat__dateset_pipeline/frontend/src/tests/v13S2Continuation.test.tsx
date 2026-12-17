import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { V13Handoffs } from "../v13/Handoffs";

const receipt = {
  s2_batch_id: "S2-2026-12",
  s2_source_revision: "s2-r2",
  receipt_ref: "evidence:receipt-46",
  received_at: "2026-12-10T10:30:00Z",
  recorded_at: "2026-12-10T11:00:00Z",
};
const originalHash = "a".repeat(64);
const correctedHash = "b".repeat(64);
const successor = { id: "corrected", batch_id: "订正批次", source_revision: "s3-r4", total_units: 1, comparison_count: 0 };
const comparison = {
  previous_unit_id: "Q-01",
  from_revision: originalHash,
  to_revision: correctedHash,
  change_summary: "替换过期依据并补充出处",
  s3_evidence_ref: "evidence:s3-pass-2",
  s4_evidence_ref: "evidence:s4-check-9",
};

function setup({ canWrite = true, received = false, linked = false, compared = false } = {}) {
  const requests: { path: string; body?: unknown }[] = [];
  const returned = { id: "returned", mode: "formal", status: "RETURNED_TO_S2", batch_id: "原退回批次", source_revision: "s3-r3", unit_count: 1, blocked_reasons: [] };
  const imports = [
    returned,
    { id: successor.id, batch_id: successor.batch_id, source_revision: successor.source_revision, mode: "formal", status: "WAITING_VERIFICATION", unit_count: 1, blocked_reasons: [] },
    { ...returned, id: "other-returned", batch_id: "另一退回批次" },
    { ...returned, id: "demo", batch_id: "演示批次", mode: "demo", status: "WAITING_VERIFICATION" },
    { ...returned, id: "cancelled", batch_id: "撤销批次", status: "CANCELLED" },
  ];
  const recordedComparison = () => ({ ...comparison, recorded_at: "2026-12-10T11:05:00Z" });
  vi.stubGlobal("fetch", vi.fn(async (path: string, init: RequestInit = {}) => {
    if (init.method === "PUT") {
      requests.push({ path, ...(init.body ? { body: JSON.parse(String(init.body)) as unknown } : {}) });
      if (path.endsWith("/returned/s2-receipt")) {
        received = true;
        return Response.json(receipt);
      }
      if (path.endsWith("/returned/s2-successors/corrected")) {
        linked = true;
        return Response.json(successor);
      }
      if (path.endsWith("/corrected/s2-version-comparisons/index-corrected")) {
        compared = true;
        return Response.json(recordedComparison());
      }
    }
    if (path.includes("/imports?")) return Response.json({ items: imports, total: imports.length });
    if (path.includes("/handoffs?")) return Response.json({ items: [], total: 0 });
    if (path.endsWith("/returned/s2-continuation")) return Response.json({
      receipt: received ? receipt : null,
      successors: linked ? [{ ...successor, comparison_count: compared ? 1 : 0 }] : [],
    });
    if (path.endsWith("/corrected/s2-version-comparisons")) return Response.json({
      original_units: [{ unit_id: "Q-01", content_revision: originalHash }],
      items: [{ unit_id: "Q-01B", unit_index_id: "index-corrected", content_revision: correctedHash, comparison: compared ? recordedComparison() : null }],
    });
    return Response.json({ message: "Unexpected request" }, { status: 404 });
  }));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><MemoryRouter><V13Handoffs canWrite={canWrite}/></MemoryRouter></QueryClientProvider>);
  return { requests, user: userEvent.setup() };
}

afterEach(() => vi.unstubAllGlobals());

it("在原退回批次登记 S2 接收批次、修订和回执引用", async () => {
  const { requests, user } = setup();
  await screen.findByRole("option", { name: /原退回批次/ });
  await user.selectOptions(screen.getByLabelText("交接来源批次"), "returned");
  await user.type(await screen.findByLabelText("S2 接收批次编号"), receipt.s2_batch_id);
  await user.type(screen.getByLabelText("S2 来源修订"), receipt.s2_source_revision);
  await user.type(screen.getByLabelText("S2 回执引用"), receipt.receipt_ref);
  await user.click(screen.getByRole("button", { name: "保存 S2 接收回执" }));
  await waitFor(() => expect(requests).toEqual([{
    path: "/api/s4/v2/imports/returned/s2-receipt",
    body: { s2_batch_id: "S2-2026-12", s2_source_revision: "s2-r2", receipt_ref: "evidence:receipt-46" },
  }]));
  expect(await screen.findByText(receipt.receipt_ref, { exact: false })).toBeVisible();
});

it("关联活跃正式订正来源并从实际题目版本提交逐题比较", async () => {
  const { requests, user } = setup({ received: true });
  await screen.findByRole("option", { name: /原退回批次/ });
  await user.selectOptions(screen.getByLabelText("交接来源批次"), "returned");
  const select = await screen.findByLabelText("待关联的订正来源");
  expect(within(select).getAllByRole("option")).toHaveLength(2);
  expect(within(select).getByRole("option", { name: /订正批次.*s3-r4/ })).toBeInTheDocument();
  await user.selectOptions(select, "corrected");
  await user.click(screen.getByRole("button", { name: "关联订正来源" }));
  const original = await screen.findByLabelText("原批次题目");
  await user.selectOptions(original, "Q-01");
  expect(screen.getByText(originalHash)).toBeVisible();
  expect(screen.getByText(correctedHash)).toBeVisible();
  await user.type(screen.getByLabelText("变更摘要"), comparison.change_summary);
  await user.type(screen.getByLabelText("S3 回验证据引用（可选）"), comparison.s3_evidence_ref);
  await user.type(screen.getByLabelText("S4 核实证据引用（可选）"), comparison.s4_evidence_ref);
  await user.click(screen.getByRole("button", { name: "保存逐题版本比较" }));
  await waitFor(() => expect(requests).toEqual([
    { path: "/api/s4/v2/imports/returned/s2-successors/corrected" },
    { path: "/api/s4/v2/imports/corrected/s2-version-comparisons/index-corrected", body: comparison },
  ]));
  expect(await screen.findByText(/已登记 1 \/ 1 题/)).toBeVisible();
});

it("审计员可查看接收回执和历史逐题比较", async () => {
  const { requests, user } = setup({ canWrite: false, received: true, linked: true, compared: true });
  await screen.findByRole("option", { name: /原退回批次/ });
  await user.selectOptions(screen.getByLabelText("交接来源批次"), "returned");
  expect(await screen.findByText(receipt.receipt_ref, { exact: false })).toBeVisible();
  expect(await screen.findByText(comparison.change_summary, { exact: false })).toBeVisible();
  expect(screen.getByText(comparison.s3_evidence_ref, { exact: false })).toBeVisible();
  expect(screen.getByText(comparison.s4_evidence_ref, { exact: false })).toBeVisible();
  expect(screen.queryByRole("button", { name: /保存 S2 接收回执|关联订正来源|保存逐题版本比较/ })).not.toBeInTheDocument();
  expect(requests).toEqual([]);
});
