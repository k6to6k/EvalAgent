import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { apiUrl } from "../api";
import { Empty, ErrorNotice, PageHeader, Panel, QueryState } from "../components/Common";
import { newUuid } from "../uuid";
import { apiV2 } from "./api";
import { NativeReview } from "./NativeS5";

type Operation = "prepare" | "check" | "sign" | "submit";
type Job = {
  id: string;
  operation: Operation;
  previous_job_id: string | null;
  state: "PENDING" | "RUNNING" | "DONE" | "FAILED";
  error_message?: string | null;
  result: {
    release_authorized?: boolean;
    receipt_id?: string;
    checks?: {layer: string; status: string; detail?: string}[];
    ledger?: {mode: string; state: string; unit_count: number};
  };
};
type Handoff = {id: string; batch_id: string; status: string; snapshot_hash: string; unit_count: number};
type Inbox = {configured: boolean; native?: boolean; items: Handoff[]};

const labels: Record<Operation, string> = {
  prepare: "生成六文件", check: "运行 S5 检查", sign: "签核", submit: "提交入库",
};
const jobState = {PENDING: "已排队", RUNNING: "执行中", DONE: "已执行", FAILED: "失败"};
const files = ["questions.jsonl", "gold.jsonl", "metadata.jsonl", "provenance.jsonl",
  "validation_report.json", "manifest.json"];

const inboxKey = ["s5", "handoffs"] as const;

export function S5Release() {
  const [selected, select] = useState("");
  const client = useQueryClient();
  const inbox = useQuery({
    queryKey: inboxKey, queryFn: ({signal}) => apiV2<Inbox>("/s5/handoffs", {signal}),
  });
  const handoff = inbox.data?.items.find(row => row.id === selected) ?? inbox.data?.items[0];
  return <>
    <PageHeader title="S5 入库" description="验收 S4 正式交接批次，签核后提交入库。" />
    <QueryState pending={inbox.isPending} error={inbox.error}>
      {inbox.data?.native && <p>平台内置入库 · 自动接收 S4 正式快照，签核后自动同步回执。</p>}
      {inbox.data && (!inbox.data.configured && !inbox.data.native
        ? <Empty title="S5 尚未配置" description="配置完成后可从这里验收正式交接批次。" />
        : !handoff
          ? <Empty title="暂无待接收批次" description={inbox.data.native ? "S4 运营生成正式快照后会自动出现在这里，无需登记外发。" : "由 S4 运营先导出正式交接包并登记发送。"} />
          : <>
            <Panel title="正式交接批次">
              <label>批次 <select value={handoff.id} onChange={event => select(event.target.value)}>
                {inbox.data.items.map(row => <option key={row.id} value={row.id}>{row.batch_id} · {row.unit_count} 题</option>)}
              </select></label>
              <button type="button" className="button" onClick={() => void client.invalidateQueries({queryKey: inboxKey})}>刷新批次</button>
            </Panel>
            {inbox.data.native ? <NativeReview key={handoff.id} handoff={handoff} /> : <ReleaseWork key={handoff.id} handoff={handoff} />}
          </>)}
    </QueryState>
  </>;
}

function ReleaseWork({handoff}: {handoff: Handoff}) {
  const client = useQueryClient();
  const [error, setError] = useState<Error | null>(null);
  const [busy, setBusy] = useState(false);
  const base = `/s5/handoffs/${handoff.id}`;
  const jobKey = ["s5", "jobs", handoff.id];
  const list = useQuery({
    queryKey: jobKey, queryFn: ({signal}) => apiV2<{items: Job[]}>(base + "/jobs", {signal}),
    refetchInterval: query => query.state.data?.items.some(job => job.state === "RUNNING" || job.state === "PENDING")
      ? 1500 : false,
  });
  const jobs = list.data?.items ?? [];
  const running = jobs.some(job => job.state === "RUNNING" || job.state === "PENDING");
  const prepared = jobs.find(job => job.operation === "prepare" && job.state === "DONE");
  const checked = jobs.find(job => job.operation === "check" && job.previous_job_id === prepared?.id);
  const signed = jobs.find(job => job.operation === "sign" && job.state === "DONE" && job.previous_job_id === checked?.id);
  const submitted = jobs.find(job => job.operation === "submit" && job.state === "DONE" && job.result.ledger?.state === "released");
  const submitFailed = jobs.some(job => job.operation === "submit" && job.state === "FAILED" && job.previous_job_id === signed?.id);
  const acked = handoff.status === "S5_ACK";
  const accepted = handoff.status === "S5_ACCEPTED";
  const download = submitted ?? prepared;

  async function post(path: string, body: Record<string, unknown> = {}) {
    setBusy(true);
    setError(null);
    try {
      await apiV2(base + path, {method: "POST", body});
      await Promise.all([client.invalidateQueries({queryKey: jobKey}), client.invalidateQueries({queryKey: inboxKey})]);
    } catch (failure) {
      setError(failure instanceof Error ? failure : new Error("S5 操作未完成。"));
    } finally {
      setBusy(false);
    }
  }
  const run = (operation: Operation, previous?: Job) => void post("/jobs", {
    operation, request_id: newUuid(), snapshot_hash: handoff.snapshot_hash,
    ...(previous ? {previous_job_id: previous.id} : {}),
  });

  return <>
    <Panel title={handoff.batch_id}>
      <p>交接状态 {handoff.status} · {handoff.unit_count} 题</p>
      <ErrorNotice error={error} />
      <QueryState pending={list.isPending} error={list.error}>
        <div className="button-row">
          <button type="button" className="button" disabled={busy || accepted || acked} onClick={() => void post("/ack")}>核对并登记 ACK</button>
          <button type="button" className="button" disabled={busy || running || Boolean(signed) || Boolean(submitted) || accepted} onClick={() => run("prepare")}>{labels.prepare}</button>
          <button type="button" className="button" disabled={busy || running || !prepared || (Boolean(signed) && !submitFailed) || Boolean(submitted) || accepted} onClick={() => run("check", prepared)}>{submitFailed ? "重新运行检查" : labels.check}</button>
          <button type="button" className="button" disabled={busy || running || !acked || checked?.result.release_authorized !== true || Boolean(signed)} onClick={() => run("sign", checked)}>{labels.sign}</button>
          <button type="button" className="button" disabled={busy || running || !acked || !signed || Boolean(submitted)} onClick={() => run("submit", signed)}>{labels.submit}</button>
          {submitted && !accepted && <button type="button" className="button" disabled={busy}
            onClick={() => void post(`/jobs/${submitted.id}/publish-receipt`)}>同步正式回执到 S4</button>}
        </div>
        {prepared && !checked?.result.release_authorized && !submitted &&
          <p>生成快照后，用绑定该快照的正式 S3、S4 证据和 S5 批准件运行检查。</p>}
        {submitted && <p>正式台账已登记 {submitted.result.ledger?.unit_count} 题。{accepted ? "S4 已收到正式回执。" : "待同步 S4 回执。"}</p>}
        {checked?.result.checks?.length ? <div className="table-scroll"><table>
          <thead><tr><th>检查项</th><th>结论</th><th>详情</th></tr></thead>
          <tbody>{checked.result.checks.map((check, index) => <tr key={`${check.layer}-${index}`}>
            <td>{check.layer}</td><td>{check.status}</td><td>{check.detail ?? "—"}</td>
          </tr>)}</tbody>
        </table></div> : null}
      </QueryState>
    </Panel>
    {download && <Panel title={submitted ? "冻结交付文件" : "待审核文件"}>
      <ul>{files.map(file => <li key={file}><a href={apiUrl(`${base}/jobs/${download.id}/artifacts/${file}`, "v2")}>{file}</a></li>)}</ul>
      {prepared && <a href={apiUrl(`${base}/jobs/${prepared.id}/artifacts/snapshot.json`, "v2")}>下载审核快照</a>}
    </Panel>}
    {jobs.length > 0 && <Panel title="操作记录">
      <ul>{jobs.map(job => <li key={job.id}>
        {labels[job.operation]} · {jobState[job.state]}{job.error_message ? ` · ${job.error_message}` : ""}
      </li>)}</ul>
    </Panel>}
  </>;
}
