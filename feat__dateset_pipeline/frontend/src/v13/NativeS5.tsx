import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { apiUrl } from "../api";
import { ErrorNotice, PageHeader, Panel, QueryState } from "../components/Common";
import { apiV2 } from "./api";
import { datasetNames } from "./datasets";

type Overview = {
  native: boolean;
  signers: {id: string; name: string; username: string}[];
  policy: {title: string; signer_id: string} | null;
  items: {dataset: string; candidates: number; released: number}[];
};
const root = "/s5/native";
type Batch = {id: string; snapshot_hash: string; status: string; batch_id: string; unit_count: number};
type Review = {
  digest: string;
  authorized: boolean;
  index: string | null;
  package: {
    "questions.jsonl": {unit_id: string; question?: string; dataset: string}[];
    "gold.jsonl": unknown[];
    "provenance.jsonl": {source_unit_id: string}[];
    "validation_report.json": {checked: number; passed: number; problems: string[]; s3_min_percent?:number;
      d6_schema?: {unit_id:string; ratios:Record<string,number|null>; over_limit:boolean}[]};
    "manifest.json": {version: string; changelog: string};
  };
};

export function NativeReview({handoff}: {handoff: Batch}) {
  const client = useQueryClient();
  const path = root + "/" + handoff.id;
  const [confirmed, confirm] = useState(false);
  const review = useMutation({mutationFn: () => apiV2<Review>(path + "/review", {method: "POST", body: {}})});
  const publish = useMutation({
    mutationFn: (digest: string) => apiV2(path + "/publish", {method: "POST", body: {digest, snapshot_hash: handoff.snapshot_hash}}),
    onSuccess: () => client.invalidateQueries({queryKey: ["s5"]}),
    onError: () => confirm(false),
  });
  const data = review.data;
  const report = data?.package["validation_report.json"];
  if (handoff.status === "S5_ACCEPTED" || publish.isSuccess) return <Panel title="已入库">
    <p>{handoff.batch_id} · {handoff.unit_count} 题 · 正式回执已同步</p>
    <a className="button" href={apiUrl(path + "/archive.zip", "v2")}>下载冻结六文件 ZIP</a>
  </Panel>;
  return <Panel title="待审核">
    <p>{handoff.batch_id} · {handoff.unit_count} 题</p>
    <button className="button" disabled={review.isPending || publish.isPending} onClick={() => {
      confirm(false); publish.reset(); review.mutate();
    }}>{review.isPending ? "检查中…" : "生成六文件并检查"}</button>
    <ErrorNotice error={review.error ?? publish.error} />
    {data && report && <>
      <h3>{report.problems.length ? "待处理 " + report.problems.length + " 项" : "检查通过"}</h3>
      <p>版本 {data.package["manifest.json"].version} · {data.package["manifest.json"].changelog} · S3 通过 {report.passed} / {report.checked} · 语料索引 {data.index ?? "未登记"}</p>
      {report.s3_min_percent && <p>S3 最低通过率 {report.s3_min_percent}%</p>}
      {!!report.d6_schema?.length && <details><summary>抽取词表检查 · {report.d6_schema.filter(x=>x.over_limit).length} 题兜底类型超过 30%</summary>
        {report.d6_schema.map(row=><p key={row.unit_id}>{row.unit_id} · {Object.entries(row.ratios).map(([k,v])=>k+" "+(v===null?"无样本":(100*v).toFixed(1)+"%")).join(" · ")} {row.over_limit?"超限，需核对词表":""}</p>)}
      </details>}
      {report.problems.map((problem, i) => <p role="alert" key={i}>{problem}</p>)}
      <h3>逐题审核</h3>
      {data.package["questions.jsonl"].map((q, i) => <details key={q.unit_id}>
        <summary>{data.package["provenance.jsonl"][i].source_unit_id} → {q.unit_id} · {q.question ?? q.dataset}</summary>
        <pre style={{whiteSpace:"pre-wrap", overflowWrap:"anywhere"}}>{JSON.stringify({题目:q, 最终金标:data.package["gold.jsonl"][i], 来源:data.package["provenance.jsonl"][i]}, null, 2)}</pre>
      </details>)}
      {!data.authorized ? <p>仅管理员授权的签核人可以提交入库。</p> : !report.problems.length && <>
        <p><label className="checkbox-label"><input type="checkbox" checked={confirmed} onChange={e => confirm(e.target.checked)} /> 我已核对本批题目、最终金标及来源，同意冻结入库。</label></p>
        <button className="button" disabled={!confirmed || publish.isPending} onClick={() => publish.mutate(data.digest)}>
          {publish.isPending ? "入库中…" : "签核并正式入库"}
        </button>
      </>}
    </>}
  </Panel>;
}

export function DatasetInventory() {
  const [title, setTitle] = useState("");
  const [signer, setSigner] = useState("");
  const [file, setFile] = useState<File>();
  const overview = useQuery({queryKey:["s5", "inventory"], queryFn: () => apiV2<Overview>(root + "/overview")});
  const data = overview.data;
  const save = useMutation({
    mutationFn: async () => {
      const hashes = (await file?.text() ?? "").trim().toLowerCase().split(/\s+/);
      if (hashes.some(h => !/^[a-f0-9]{64}$/.test(h))) throw new Error("请上传每行一个 SHA-256 摘要的文本文件。");
      return apiV2(root + "/policy", {method:"POST", body:{title:title.trim(), signer_id:signer, hashes}});
    },
    onSuccess: async () => { await overview.refetch(); },
  });
  return <>
    <PageHeader title="数据集与入库" description="统计正式批次的候选题和平台内置台账中已冻结的题目。" />
    <QueryState pending={overview.isPending} error={overview.error}>
      {data && <>
        <Panel title="数据集库存">
          <p>候选题 {data.items.reduce((n,r) => n+r.candidates, 0)} 道 · 已入库 {data.items.reduce((n,r) => n+r.released, 0)} 道</p>
          <p>合同 12 集 / 2200 单元，已入库 {data.items.filter(r=>r.dataset!=="QA-D4C").reduce((n,r)=>n+r.released,0)} 单元。QA-D4C 可答对照另计 {data.items.find(r=>r.dataset==="QA-D4C")?.released??0} / 100。</p>
          <table><thead><tr><th>数据集</th><th>候选题（按导入版本）</th><th>已入库</th></tr></thead>
            <tbody>{data.items.map(r => <tr key={r.dataset}><td>{r.dataset} · {datasetNames[r.dataset]}</td><td>{r.candidates}</td><td>{r.released}</td></tr>)}</tbody>
          </table>
          <button className="button" onClick={() => void overview.refetch()}>刷新统计</button>
        </Panel>
        {data.native && <Panel title="语料索引与签核授权">
          <p>{data.policy ? "当前索引 " + data.policy.title + " · 签核人 " + (data.signers.find(s => s.id === data.policy?.signer_id)?.username ?? "请重新授权") : "尚未登记。S5 可审核，暂不能正式入库。"}</p>
          <label>索引版本<input maxLength={160} value={title} onChange={e => setTitle(e.target.value)} /></label>
          <label>被测语料 SHA-256 索引（每行一个摘要）<input type="file" accept=".txt" onChange={e => setFile(e.target.files?.[0])} /></label>
          <label>签核人<select value={signer} onChange={e => setSigner(e.target.value)}>
            <option value="">请选择独立的 S5 账号</option>
            {data.signers.map(s => <option key={s.id} value={s.id}>{s.name} · {s.username}</option>)}
          </select></label>
          <p>保存后立即替换当前授权，待入库批次需重新检查。历史签核仍保留。</p>
          <button className="button" disabled={!title.trim() || !file || !signer || save.isPending} onClick={() => save.mutate()}>保存索引与授权</button>
          <ErrorNotice error={save.error} />
          {save.isSuccess && <p role="status">新索引及签核授权已生效。</p>}
        </Panel>}
      </>}
    </QueryState>
  </>;
}
