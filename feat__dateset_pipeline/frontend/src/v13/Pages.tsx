import { useState } from "react";
import { Link, useNavigate, useParams, useSearchParams } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ChevronRight, Folder } from "lucide-react";
import { useList } from "../hooks";
import type { User } from "../types";
import { ErrorNotice, PageHeader, Panel, QueryState, RefreshButton, Empty } from "../components/Common";
import { formatTime, safeText } from "../format";
import { ApiError, apiUrl } from "../api";
import { apiV2, listV2 } from "./api";
import { useV13Command } from "./useV13Command";
import { FeedbackForBatch } from "./Learning";
import { BatchMaintenance } from "./Governance";
import { ProfileLifecycle, type CurrentProfileRevision } from "./ProfileLifecycle";
import { V13Ingress } from "./Ingress";
import { isBatchClosed } from "./types";
import type { V13Batch, V13Import, V13Report, V13Task, V13TaskBatch, WorkflowKind } from "./types";

import { datasetNames } from "./datasets";
const datasets=Object.keys(datasetNames);
const kinds={VERIFICATION:"全量核实",OBSERVATION:"双人观测"};

function TaskPauseControl({path, scope, pausedAt, sourcePausedAt}: {
  path: string; scope: "批次" | "计划"; pausedAt?: string | null; sourcePausedAt?: string | null;
}) {
  const client = useQueryClient();
  const update = useMutation({
    mutationFn: (paused: boolean) => apiV2(path, {method: "PUT", body: {paused}}),
    onSuccess: () => client.invalidateQueries({queryKey: ["v13"]}),
  });
  const paused = Boolean(pausedAt);
  return <Panel title="标注员作业">
    {sourcePausedAt && <p className="notice warm">来源批次已暂停。该批次恢复后，单独暂停的计划仍需恢复。</p>}
    <p>{pausedAt ? `${scope}作业已暂停 · ${formatTime(pausedAt)}` : `暂停后，标注员待办会隐藏该${scope}的题目。`}</p>
    <ErrorNotice error={update.error}/>
    <button type="button" className="button" disabled={update.isPending} onClick={() => update.mutate(!paused)}>
      {paused ? "恢复" : "暂停"}{scope}作业
    </button>
  </Panel>;
}

function DeleteV13Record({path, label, description, returnTo}: {
  path: string; label: string; description: string; returnTo: string;
}) {
  const client = useQueryClient();
  const navigate = useNavigate();
  const [confirming, setConfirming] = useState(false);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<unknown>(null);

  async function remove() {
    setPending(true);
    setError(null);
    try {
      await apiV2(path, {method: "DELETE"});
      navigate(returnTo, {replace: true});
      void client.invalidateQueries({queryKey: ["v13"]});
    } catch (failure) {
      setError(failure);
      setPending(false);
    }
  }

  return <Panel title="删除与撤销分派">
    {confirming ? <>
      <p className="notice warm">{description} 既有封存记录留存审计。</p>
      <ErrorNotice error={error}/>
      <div className="form-actions">
        <button className="button" type="button" disabled={pending} onClick={() => setConfirming(false)}>取消</button>
        <button className="button primary" type="button" disabled={pending} onClick={() => void remove()}>确认{label}</button>
      </div>
    </> : <button className="button" type="button" onClick={() => {setError(null); setConfirming(true);}}>{label}</button>}
  </Panel>;
}

export function V13Profiles({user}:{user?:User}={}) {
  const query=useQuery({queryKey:["v13","profiles"],queryFn:({signal})=>apiV2<{dataset:string;quota:number;kind:string;version:string;manual_version:string;formal_enabled:boolean;blocked_reasons:string[]}[]>("/profiles",{signal})});
  return <><PageHeader title="当前任务配置" description="13类有限表单与冻结版本；本地基线不等同正式协议、专业词表或审批已经对齐。"/><Panel title="v1.3 配置与待确认项"><QueryState pending={query.isPending} error={query.error}><div className="table-scroll"><table><thead><tr><th>数据集</th><th>配额 / 单位</th><th>版本</th><th>正式状态与限制</th></tr></thead><tbody>{query.data?.map(profile=><tr key={profile.dataset}><td><strong>{profile.dataset}</strong> {datasetNames[profile.dataset]}</td><td>{profile.quota} {profile.dataset==="QA-D6"?"片段":profile.dataset==="SEC-D1"?"组":profile.dataset==="SEC-D3"?"对":"单元"}</td><td>{profile.version}<p>{profile.manual_version}</p></td><td>{profile.formal_enabled?"常规全量双标放行条件":"须批准专项交接规则"}{profile.blocked_reasons.map(reason=><p key={reason}>{reason}</p>)}</td></tr>)}</tbody></table></div></QueryState></Panel>{user&&user.roles.some(r=>r==="lead"||r==="auditor")&&<ProfileLifecycle user={user}/>}</>;
}

const readinessNames:Record<string,string>={
  RETURNED_TO_S2:"已退回 S2", WAITING_VERIFICATION:"待完成逐题核实",
  WAITING_EVIDENCE:"待处理交接阻塞项", WAITING_S3_EVIDENCE_CHECK:"待核对交接证据",
  WAITING_POLICY:"待检查交接规则", READY_FOR_S5:"可交接 S5",
};
export function ProgressSummary({report}:{report:V13Report}) {
  const total=Number(report.N??0),verified=Number(report.verified_count??report.verification_completed??0);
  if (report.full_dual) return <div className="v13-progress">
    <div><strong>已完成双人标注 {report.paired_completed ?? 0} / {total}</strong><p>每题两份封存复核</p></div>
    <div><strong>已核实 {verified} / {total}</strong><p>统计后合并双签，分歧须单独处理</p></div>
    <div><strong>{readinessNames[report.readiness??""]??"待核对批次状态"}</strong>
      {!!report.blockers?.length&&<p>待处理事项 {report.blockers.length} 项，详见新版过程交接。</p>}</div>
  </div>;
  return <div className="v13-progress"><div><strong>全量 N = {total}</strong><p>已核实 {verified} 条</p><p>待核实 {Math.max(0,total-verified)} 条</p></div><div><strong>观测单元 n = {Number(report.n??0)}</strong><p>有效配对 {Number(report.observation_completed??report.observation_pairs??0)} 对</p><p>观测记录不替代全量核实</p></div><div><strong>{report.readiness??report.state??"按服务端状态对账"}</strong>{(report.blockers??report.blocked_reasons)?.map(reason=><p key={reason}>{reason}</p>)}</div></div>;
}

export function V13Overview({user}:{user:User}) {
  const [source,setSource]=useState("");
  const manager=user.roles.some(r=>["lead","auditor"].includes(r));
  const canWork=manager||user.roles.includes("annotator");
  const s5Only=user.roles.includes("s5")&&!canWork;
  const query=useQuery({queryKey:["v13",manager?"imports":"tasks"],enabled:canWork,queryFn:({signal})=>listV2<V13Import|V13Task>(manager?"/imports":"/me/tasks",signal)});
  const work=useQuery({queryKey:["v13","overview",source],enabled:manager&&!!source,
    queryFn:({signal})=>apiV2<V13Report & {pair_queue?:{outcome:string;issue_status?:string;verified?:boolean}[]; revision_queue?:{reasons:string[]}[];content_blockers?:string[]}>(`/imports/${source}/report`,{signal})});
  if(s5Only)return <PageHeader title="S5 交接专员" description="该角色已启用。S5 工作功能由后续版本接入。"/>;
  const open=work.data?.pair_queue?.filter(item=>item.issue_status==="OPEN"&&!item.verified)??[];
  return <><PageHeader title="人工核实与质量观测" eyebrow="S4 · V1.3" description="每题由两名不同人员独立作答、复核。系统按全批原始要点计算普通 Cohen’s κ。" action={<RefreshButton onClick={()=>{void query.refetch();if(source)void work.refetch();}}/>}/><Panel title="当前流程"><div className="v13-workflow"><span>S3 有效数据</span><span>全量双人标注</span><span>核对双签与分歧</span><span>S5 独立七层验收</span></div><p className="notice warm">双方全部同判一个类别时，一致性特殊通过，仍需检查内容。单方标签恒定时转仲裁。外部协议、D6完整词表和主仓映射的状态以实际证据为准。</p></Panel>{canWork&&<Panel title={manager?"当前接入批次":"本人任务"}><QueryState pending={query.isPending} error={query.error}><p>当前可见 {query.data?.total??0} 条记录。</p><Link className="button primary" to={manager?"/v13/imports":"/v13/tasks"}>{manager?"进入候选接入与计划":"进入我的核实任务"}</Link></QueryState></Panel>}{manager&&<Panel title="批次待办">
    <label>查看来源<select value={source} onChange={e=>setSource(e.target.value)}>
      <option value="">请选择来源</option>{(query.data?.items as V13Import[]|undefined)?.map(row=><option key={row.id} value={row.id}>{row.batch_id} · {row.source_revision}</option>)}
    </select></label>
    <ErrorNotice error={work.error}/>
    {source&&work.isFetching&&<p>正在核对进度…</p>}
    {source&&work.data&&<>
      <ProgressSummary report={work.data}/>
      <p>待专家处理 {open.filter(row=>row.outcome==="EXPERT").length} 题 · 待修订 {open.filter(row=>row.outcome==="REPAIR").length} 题 · 待处理材料 {open.filter(row=>row.outcome==="MATERIAL").length} 题</p>
      <p>当前待复验 {work.data.revision_queue?.filter(row=>row.reasons.includes("待复验")).length??0} 题
        · 待批次汇总 {work.data.content_blockers?.filter(code=>code.startsWith("OBSERVATION_NOT_CALCULATED:")).length??0} 批</p>
      <div className="desk-actions">
        <Link className="button" to={`/v13/imports/${source}`}>接入与派发</Link>
        <Link className="button" to={`/v13/governance?source=${source}`}>分歧与复验</Link>
        <Link className="button" to={`/v13/handoffs?source=${source}`}>检查交接条件</Link>
      </div>
    </>}
  </Panel>}</>;
}

export function V13Imports({canWrite}:{canWrite:boolean}) {
  const client=useQueryClient();
  const query=useQuery({queryKey:["v13","imports"],queryFn:({signal})=>listV2<V13Import>("/imports",signal)});
  return <><PageHeader title="v1.3 候选接入" description="接收 openkb.s3-s4.v2。保留S3原始分母、失败归档与递补血缘；每个当前有效单元均须有PASS证据。"/>{canWrite&&<V13Ingress onImported={async()=>{await client.invalidateQueries({queryKey:["v13"]});}}/>}<Panel title="接入记录"><QueryState pending={query.isPending} error={query.error}>{query.data?.items.length?<div className="table-scroll"><table><thead><tr><th>生产批次</th><th>版本 / 模式</th><th>全量单元</th><th>状态</th><th>操作</th></tr></thead><tbody>{query.data.items.map(item=><tr key={item.id}><td>{item.batch_id}</td><td>{item.source_revision} · {item.mode}</td><td>{item.unit_count}</td><td>{item.status}<p>{item.blocked_reasons?.join("；")}</p></td><td><Link to={`/v13/imports/${item.id}`}>核对全量账 / 创建计划</Link></td></tr>)}</tbody></table></div>:<Empty title="尚无新版候选"/>}</QueryState></Panel></>;
}

export function V13ImportDetail({ canWrite }: { canWrite: boolean }) {
  const { id } = useParams();
  const client = useQueryClient();
  const navigate = useNavigate();
  const detail = useQuery({
    queryKey: ["v13", "import", id],
    queryFn: ({ signal }) => apiV2<V13Import & { units?: { unit_id: string; dataset: string }[]; original_primary_count?:number;original_complete_count?:number;retained_primary?:{unit_id:string;dataset:string;user_id:string}[] }>(`/imports/${id}`, { signal }),
  });
  const report = useQuery({
    queryKey: ["v13", "report", id],
    queryFn: ({ signal }) => apiV2<V13Report & {groups?:{id:string;dataset:string;state:string;name:string;unit_ids:string[]}[]}>(`/imports/${id}/report`, { signal }),
  });
  const users = useList<User>("/users", canWrite);
  const configurations = useQuery({
    queryKey: ["v13", "profile-revisions"],
    queryFn: ({ signal }) => listV2<CurrentProfileRevision>("/profile-revisions", signal),
    enabled: canWrite,
  });
  const [profileId, setProfileId] = useState("");
  const [legacyKind, setKind] = useState<WorkflowKind>("VERIFICATION");
  const dual = detail.data?.full_dual === true;
  const kind = dual ? "OBSERVATION" : legacyKind;
  const [selectedDataset, setDataset] = useState("");
  const [assignees, setAssignees] = useState<string[]>([]);
  const [assignments, setAssignments] = useState<Record<string, Map<string, string>>>({});
  const [unitSearch, setUnitSearch] = useState("");
  const [groupMode, setGroupMode] = useState(false);
  const [carry, setCarry] = useState(false);
  const upgrade = useV13Command();
  const resumeOriginal = useV13Command();
  const [groupName, setGroupName] = useState("");
  const [groupSize, setGroupSize] = useState(25);
  const [groupIds, setGroupIds] = useState<string[]>([]);
  const [a, setA] = useState("");
  const [b, setB] = useState("");
  const [seed, setSeed] = useState(20261030);
  const [error, setError] = useState<Error | null>(null);
  const [pending, setPending] = useState(false);

  const eligible = (users.data?.items ?? []).filter(
    (user) => user.active && user.roles.includes("annotator") && !user.roles.includes("admin"),
  );
  const available = Array.from(new Set(detail.data?.units?.map((unit) => unit.dataset)
    ?? detail.data?.datasets ?? datasets));
  const dataset = available.includes(selectedDataset) ? selectedDataset : (available[0] ?? "");
  const eligibility = useQuery({
    queryKey: ["v13", "eligibility", id, dataset],
    queryFn: ({ signal }) => apiV2<{
      items: { id: string; display_name: string; person_id: string; eligible: boolean; reasons: string[] }[];
    }>(`/imports/${id}/assignment-eligibility?dataset=${encodeURIComponent(dataset)}&workflow_kind=OBSERVATION`, { signal }),
    enabled: canWrite && dual && !!id && !!dataset,
  });
  const approved = (configurations.data?.items ?? []).filter(
    (profile) => profile.state === "APPROVED" && profile.dataset === dataset,
  );
  const units = (detail.data?.units ?? []).filter(
    (unit) => unit.dataset === dataset && typeof unit.unit_id === "string",
  )
    .sort((first, second) => first.unit_id.localeCompare(second.unit_id));
  const scope = `${id}/${dataset}`;
  const assigned = assignments[scope];
  const specified = Object.fromEntries(units.flatMap(({ unit_id }) => {
    const reviewer = assigned?.get(unit_id);
    return reviewer ? [[unit_id, reviewer]] : [];
  }));
  const specifiedCount = Object.keys(specified).length;
  const remaining = units.length - specifiedCount;
  const matchingUnits = units.filter(({ unit_id }) =>
    unit_id.toLowerCase().includes(unitSearch.trim().toLowerCase()),
  );
  const groups = report.data?.groups?.filter(row=>row.dataset===dataset)??[];
  const assignedIds = new Set(groups.flatMap(row=>row.unit_ids));
  const unassigned = units.filter(row=>!assignedIds.has(row.unit_id));
  const carried = detail.data?.retained_primary?.filter(row=>row.dataset===dataset&&!assignedIds.has(row.unit_id))??[];
  const carryRows = carried.filter(row=>row.user_id===a);
  const selectable = carry ? unassigned.filter(row=>carryRows.some(item=>item.unit_id===row.unit_id)) : unassigned;
  const useGroup = dual && (carry || groupMode || groups.length>0);
  const chosen = groupIds.filter(uid=>selectable.some(row=>row.unit_id===uid));
  const canCreate = Boolean(detail.data && dataset) && (kind === "VERIFICATION"
    ? assignees.length > 0 || (specifiedCount > 0 && remaining === 0)
    : Boolean(a && b && a !== b && (!useGroup || chosen.length)));

  async function create() {
    setError(null);
    setPending(true);
    try {
      const verification = kind === "VERIFICATION";
      const result = await apiV2<V13Batch>(verification ? "/verification-batches" : "/observation-batches", {
        method: "POST",
        body: {
          import_id: id,
          dataset,
          ...(profileId && !carry ? { profile_revision_id: profileId } : { manual_version: "manual-v1.3", profile_version: "s4-v1.3" }),
          ...(verification
            ? { assignee_ids: assignees, ...(specifiedCount ? { unit_assignees: specified } : {}) }
            : { annotator_a: a, annotator_b: b, ...(useGroup ? {unit_ids:chosen,group_name:groupName.trim()||undefined,...(carry?{carry_primary:true}:{})} : dual ? {} : {seed}) }),
        },
      });
      await client.invalidateQueries({ queryKey: ["v13"] });
      navigate(`/v13/batches/${result.id}`);
    } catch (failure) {
      setError(failure instanceof Error ? failure : new Error("建队失败"));
    } finally {
      setPending(false);
    }
  }
  const reviewerOptions = eligible.map((user) => (
    <option key={user.id} value={user.id}>{user.display_name} · {user.person_id}</option>
  ));
  const eligibilityItems = eligibility.data?.items;
  const eligibilityReady = !!eligibilityItems && !eligibility.isPending && !eligibility.error;
  const observerOptions = eligibilityReady ? eligibilityItems!.filter((user) => user.eligible) : eligible;
  const blockedOptions = eligibilityReady ? eligibilityItems!.filter((user) => !user.eligible) : [];

  return <>
    <PageHeader title="全量与观测对账" description="新批次每题须取得 A/B 双签。草稿与独立作答不计入复核完成。" />
    <QueryState pending={detail.isPending} error={detail.error}>
      <Panel title={detail.data?.batch_id}>
        <ProgressSummary report={report.data ?? {}} />
        <ErrorNotice error={report.error} />
      </Panel>
    </QueryState>
    {canWrite && detail.data && !detail.error && <TaskPauseControl key={`pause-${detail.data.id}`}
      path={`/imports/${detail.data.id}/task-pause`} scope="批次" pausedAt={detail.data.tasks_paused_at}/>}
    {canWrite && detail.data && !detail.error && detail.data.status !== "RETURNED_TO_S2" && <DeleteV13Record
      key={detail.data.id}
      path={`/imports/${detail.data.id}`}
      label="删除接入记录"
      description={`删除 ${detail.data.batch_id} 后，该来源的所有计划和标注员作业都会撤下。`}
      returnTo="/v13/imports"
    />}
    {canWrite&&detail.data&&(detail.data.full_dual===false||!!detail.data.original_primary_count)&&<Panel title="按原分配接续双人标注">
      {detail.data.full_dual&&<p>原单人分派 {detail.data.original_primary_count} 题，其中已封存 {detail.data.original_complete_count} 题。双人配对数单独统计。</p>}
      <button className="button primary" disabled={resumeOriginal.pending} onClick={()=>void resumeOriginal.run("/imports/"+id+"/resume-original-pairs",{})}>
        按原分配安排另一人
      </button><ErrorNotice error={resumeOriginal.error}/>{resumeOriginal.success&&<p role="status">已接续原分派，请查看双标计划。</p>}
    </Panel>}
    {canWrite&&detail.data?.full_dual===false&&<Panel title="接续已有核实记录">
      <p>转入全量双标后，同版本、可独立追溯的单人核实可沿用为 A 席。旧抽样不进入新计划。其余题按新版重新分派。</p>
      <button className="button primary" disabled={upgrade.pending} onClick={()=>void upgrade.run("/imports/"+id+"/upgrade-full-dual",{})}>
        转入全量双标
      </button>
      <ErrorNotice error={upgrade.error}/>
    </Panel>}
    {canWrite && detail.data && detail.data.full_dual!==false && <Panel title={dual ? "创建全量双标计划" : "创建核实 / 观测计划"}>
      <div className="v13-plan-grid">
        {!dual && <label>任务类型
          <select aria-label="计划类型" value={kind} onChange={(event) => setKind(event.target.value as WorkflowKind)}>
            <option value="VERIFICATION">全量核实：每条分配一人</option>
            <option value="OBSERVATION">双人观测：固定A/B分层抽样</option>
          </select>
        </label>}
        <label>数据集
          <select aria-label="计划数据集" value={dataset} onChange={(event) => {
            setDataset(event.target.value);
            setProfileId("");
            setUnitSearch("");
            setGroupIds([]);
            setCarry(false);
            setA("");
            setB("");
          }}>
            {available.map((name) => <option key={name}>{name}</option>)}
          </select>
        </label>
        <label>冻结配置
          <select aria-label="冻结配置" disabled={carry} value={carry?"":profileId} onChange={(event) => setProfileId(event.target.value)}>
            <option value="">本地演示基线（未正式批准）</option>
            {approved.map((profile) => (
              <option key={profile.id} value={profile.id}>{profile.version} · {profile.manual_version}</option>
            ))}
          </select>
        </label>
      </div>
      <ErrorNotice error={configurations.error} />
      {kind === "VERIFICATION" ? <>
        {units.length > 0 && <details className="workspace-reference">
          <summary>逐题指定核实员</summary>
          <label>按题号搜索
            <input type="search" value={unitSearch} onChange={(event) => setUnitSearch(event.target.value)} />
          </label>
          <p className="muted">已指定 {specifiedCount} / {units.length} 题，待自动分配 {remaining} 题。</p>
          <div className="table-scroll"><table>
            <thead><tr><th>评测单元</th><th>核实员</th></tr></thead>
            <tbody>{matchingUnits.map(({ unit_id }) => <tr key={unit_id}>
              <td>{unit_id}</td>
              <td><select aria-label={`${unit_id} 核实员`} value={assigned?.get(unit_id) ?? ""} onChange={(event) => {
                const reviewer = event.target.value;
                setAssignments((previous) => ({
                  ...previous, [scope]: new Map(previous[scope]).set(unit_id, reviewer),
                }));
              }}>
                <option value="">自动分配</option>
                {reviewerOptions}
              </select></td>
            </tr>)}</tbody>
          </table></div>
          {!matchingUnits.length && <p>没有匹配的题号。</p>}
        </details>}
        <fieldset>
          <legend>剩余题目自动分配人员</legend>
          {eligible.map((user) => <label key={user.id}>
            <input type="checkbox" checked={assignees.includes(user.id)} onChange={(event) => setAssignees(
              event.target.checked ? [...assignees, user.id] : assignees.filter((id) => id !== user.id),
            )} />
            {user.display_name} · {user.person_id}
          </label>)}
        </fieldset>
      </> : <>
        <div className="v13-plan-grid">
          {([["A", a, setA], ["B", b, setB]] as const).map(([seat, value, set]) => (
            <label key={seat}>观测员{seat}
              <select aria-label={`观测员${seat}`} value={value} onChange={(event) => {set(event.target.value);if(seat==="A"&&carry)setGroupIds([]);}}>
                <option value="">选择未暴露人员</option>
                {observerOptions.map((user) => (
                  <option key={user.id} value={user.id}>{user.display_name} · {user.person_id}</option>
                ))}
              </select>
            </label>
          ))}
          {!dual && <label>冻结随机种子
            <input aria-label="观测随机种子" type="number" value={seed} onChange={(event) => setSeed(Number(event.target.value))} />
          </label>}
        </div>
        {dual && eligibility.isPending && <p className="muted">正在核对各标注员的可分配状态…</p>}
        {dual && <ErrorNotice error={eligibility.error} />}
        {dual && eligibilityReady && blockedOptions.length > 0 && <details className="workspace-reference">
          <summary>不可分配人员 · {blockedOptions.length} 人</summary>
          <ul>
            {blockedOptions.map((user) => <li key={user.id}><strong>{user.display_name}</strong> · {user.person_id} — {user.reasons.join("；")}</li>)}
          </ul>
        </details>}
        {dual ? <>
          <p>已分派 {assignedIds.size}/{units.length} 题 · 余 {unassigned.length} 题</p>
          {groups.length>0&&<ul>{groups.map(g=><li key={g.id}><Link to={`/v13/batches/${g.id}`}>{g.name} · {g.unit_ids.length} 题</Link></li>)}</ul>}
          {!!carried.length&&<label><input type="checkbox" checked={carry} onChange={e=>{setCarry(e.target.checked);setGroupIds([]);}}/>
            沿用原单人核实作为 A 席（待分派 {carried.length} 题）</label>}
          {carry&&<p>请选择原核实员为 A，再分派独立 B 席。该组仅显示 A 已封存且可沿用的题目。</p>}
          <label><input type="checkbox" checked={useGroup} disabled={carry||groups.length>0} onChange={e=>setGroupMode(e.target.checked)}/> 拆组分派</label>
          {useGroup ? <fieldset>
            <legend>本组范围 · 已选 {chosen.length} 题</legend>
            <label>组名<input value={groupName} maxLength={80} onChange={e=>setGroupName(e.target.value)}/></label>
            <div className="desk-actions">
              <label>一次选取题数<input type="number" min={1} value={groupSize||""} onChange={e=>setGroupSize(Number(e.target.value))}/></label>
              <button type="button" className="button" disabled={groupSize<1||!selectable.length} onClick={()=>setGroupIds(selectable.slice(0,groupSize).map(r=>r.unit_id))}>选取前 N 道未分派题</button>
              <button type="button" className="button" onClick={()=>setGroupIds([])}>清空本组</button>
            </div>
            <details><summary>按题号勾选未分派题</summary>
              <label>筛选未分派题<input type="search" value={unitSearch} onChange={e=>setUnitSearch(e.target.value)}/></label>
              <div className="table-scroll">{selectable.filter(r=>r.unit_id.toLowerCase().includes(unitSearch.toLowerCase())).map(r=>
                <label key={r.unit_id}><input type="checkbox" checked={chosen.includes(r.unit_id)} onChange={e=>setGroupIds(e.target.checked?[...chosen,r.unit_id]:chosen.filter(uid=>uid!==r.unit_id))}/> {r.unit_id}</label>
              )}</div>
            </details>
            <p>每组单独汇总 κ。所有组覆盖该来源后统一交接。</p>
          </fieldset>:<p>本计划覆盖该数据集全部 {units.length} 题。</p>}
        </> :
        <p className="muted">每数据集抽 max(8, ceil(10%×N)) 题，不足 8 题时全抽并登记缺口。</p>}
      </>}
      <ErrorNotice error={users.error ?? error} />
      <button className="button primary" disabled={pending || !canCreate} onClick={() => void create()}>
        创建{dual ? "全量双标" : kinds[kind]}计划
      </button>
    </Panel>}
    <Link to="/v13/batches">查看全部计划</Link>
  </>;
}


export function V13Batches() {
  const query=useQuery({queryKey:["v13","batches","OBSERVATION"],queryFn:({signal})=>listV2<V13Batch>("/observation-batches",signal)});
  return <><PageHeader title="全量双标计划" description="每组冻结题目范围，固定两名标注员并单独汇总。"/>
    <Panel title="双标分组"><QueryState pending={query.isPending} error={query.error}>
      {query.data?.items.length?<div className="table-scroll"><table>
        <thead><tr><th>数据集</th><th>分组与范围</th><th>独立 / 复核封存</th><th>状态</th><th>操作</th></tr></thead>
        <tbody>{query.data.items.map(item=><tr key={item.id}><td>{item.dataset}</td>
          <td>{item.sample_ledger?.group_name??"全量计划"} · {item.selected_ids?.length??item.sample_count} 题</td>
          <td>{item.blind_submitted} / {item.review_submitted}</td><td>{item.state}</td>
          <td><Link to={`/v13/batches/${item.id}`}>查看计划</Link></td>
        </tr>)}</tbody>
      </table></div>:<Empty/>}
    </QueryState></Panel></>;
}

/** 把接口异常转成运营可直接读的一句话（带错误码与请求标识，便于追日志）。 */
function feedbackError(failure: unknown): string {
  if (failure instanceof ApiError) {
    const parts = [failure.message];
    if (failure.code) parts.push(`（${failure.code}）`);
    if (failure.requestId) parts.push(`请求标识 ${failure.requestId}`);
    return parts.join(" ");
  }
  return failure instanceof Error ? failure.message : "未知错误，请重试。";
}

/** 复算结果摘要：把 κ/po/pe/n 与动作写清楚，避免只看到数字变化。 */
function describeObserve(result: Record<string, unknown>): string {
  if (result.action === "PERFECT_SINGLE_CLASS") {
    const labels: Record<string, string> = {correct:"正确", partial:"部分正确", wrong:"错误"};
    const label = labels[String(result.single_class)];
    return `κ 无定义 · 双方全部判为${label} · 一致性特殊通过。${label === "正确" ? "继续检查逐题内容。" : label === "错误" ? "相关题目须退回。" : "相关答案须修订并复验。"}`;
  }
  if (result.action === "CONSTANT_RATER_REVIEW") return `κ = 0 · ${String(result.constant_seat)} 席标签恒定 · 待第三人仲裁`;
  if (result.action === "NOT_APPLICABLE") return "κ 不适用 · 请完成专项检查";
  if (result.action === "ARBITRATE_RELABEL") return `κ = ${String(result.kappa)} · 需仲裁、校准和重标`;
  const kappa = result.kappa === null || result.kappa === undefined ? "未定义" : String(result.kappa);
  const action = typeof result.action === "string" ? result.action : "未返回动作";
  const parts = [`原始观测已复算并封存：κ=${kappa}，动作=${action}`];
  if (typeof result.po === "number" && typeof result.pe === "number") parts.push(`po=${result.po} pe=${result.pe}`);
  if (typeof result.n === "number") parts.push(`n=${result.n}`);
  if (typeof result.reason === "string" && result.reason) parts.push(`原因=${result.reason}`);
  return `${parts.join("，")}。以服务端记录为准。`;
}

function BatchActionNotice({status}:{status:{tone:"success"|"danger";text:string}|null}) {
  if (!status) return null;
  return <p className={`notice ${status.tone}`} role={status.tone === "danger" ? "alert" : "status"}>{status.text}</p>;
}

function BatchAssignments({ batch }: { batch: V13Batch }) {
  const assignments = [...(batch.assignments ?? [])].sort((first, second) =>
    (first.unit_id ?? first.unit_index_id).localeCompare(second.unit_id ?? second.unit_index_id),
  );
  return <details className="workspace-reference">
    <summary>查看题目分配</summary>
    <div className="table-scroll"><table>
      <thead><tr><th>评测单元</th><th>人员</th><th>席位</th><th>阶段</th></tr></thead>
      <tbody>{assignments.map((row) => <tr key={row.id}>
        <td>{row.unit_id ?? row.unit_index_id}</td>
        <td>{row.assignee_display_name ?? row.user_id}</td>
        <td>{row.seat === "V" ? "主核实" : row.seat}</td>
        <td>{row.phase === "BLIND" ? "独立判断" : "草案比对"}</td>
      </tr>)}</tbody>
    </table></div>
  </details>;
}

export function V13BatchDetail({canWrite}:{canWrite:boolean}) {
  const {id}=useParams();const client=useQueryClient();
  const query=useQuery<V13Batch>({queryKey:["v13","batch",id],refetchOnMount:"always",
    refetchInterval:state=>state.state.data&&!isBatchClosed(state.state.data.state)?5000:false,
    queryFn:({signal})=>apiV2<V13Batch>(`/batches/${id}`,{signal})});
  const [pending,setPending]=useState(false),[kind,setKind]=useState("CALIBRATION"),[reason,setReason]=useState(""),[evidence,setEvidence]=useState("{}");
  const [status,setStatus]=useState<{tone:"success"|"danger";text:string}|null>(null);
  async function command(path:string,body:unknown={},describe?:(result:Record<string,unknown>)=>string) {
    setStatus(null);setPending(true);
    try{
      const result=await apiV2<Record<string,unknown>>(path,{method:"POST",body});
      await client.invalidateQueries({queryKey:["v13"]});
      setStatus({tone:"success",text:describe?describe(result):"操作已提交，结果以服务端封存为准。"});
    }catch(failure){
      setStatus({tone:"danger",text:`操作未完成：${feedbackError(failure)}`});
    }finally{setPending(false);}
  }
  const batch=query.data;
  const [disputeUnit,setDisputeUnit]=useState("");
  const [resolution,setResolution]=useState("");
  const sourceUnits=useQuery({queryKey:["v13","import",batch?.import_id],enabled:!!batch&&kind==="DISAGREEMENT_REVIEW",
    queryFn:({signal})=>apiV2<{units:{unit_index_id:string;unit_id:string;content_revision:string}[]}>("/imports/"+batch?.import_id,{signal})});
  const selectedUnit=sourceUnits.data?.units.find(u=>u.unit_index_id===disputeUnit&&batch?.selected_ids.includes(u.unit_id));
  const closed=!!batch&&isBatchClosed(batch.state);
  const downloadReport = batch && <a className="button" download
    href={apiUrl(`/batches/${encodeURIComponent(batch.id)}/assignment-report`, "v2")}>下载分派进度报告</a>;
  const deletePlan = canWrite && batch && !query.error && !["CANCELLED", "RETURNED_TO_S2", "SUPERSEDED"].includes(batch.state) &&
    <DeleteV13Record key={batch.id} path={`/batches/${batch.id}`} label="删除计划"
      description={`删除 ${batch.dataset} · ${batch.sample_ledger?.algorithm_version==="full-dual-cohen-gate.v1"?"全量双标":kinds[batch.workflow_kind]} 计划后，该计划的全部作业都会从标注员待办撤下。`}
      returnTo="/v13/batches"/>;
  const pausePlan = canWrite && batch && !query.error && !["CANCELLED", "SUPERSEDED"].includes(batch.state) &&
    <TaskPauseControl key={`pause-${batch.id}`} path={`/batches/${batch.id}/task-pause`} scope="计划"
      pausedAt={batch.tasks_paused_at} sourcePausedAt={batch.source_tasks_paused_at}/>;
  return <><PageHeader title="计划进度与质量动作" description="原始独立记录、核实记录和观测范围保持冻结。关闭问题不等于失败批通过。" action={<div className="desk-actions">{downloadReport}<button type="button" className="button"
        disabled={query.isFetching} onClick={()=>void query.refetch()}>刷新双标进度</button></div>}/><QueryState pending={query.isPending} error={query.error}>{batch&&<><Panel title={`${batch.dataset} · ${batch.sample_ledger?.group_name??(batch.sample_ledger?.algorithm_version==="full-dual-cohen-gate.v1"?"全量双标":kinds[batch.workflow_kind])}`}><dl className="v13-key-values"><dt>状态</dt><dd>{batch.state}</dd><dt>冻结单元</dt><dd>{batch.selected_ids.length}</dd><dt>独立封存</dt><dd>{batch.blind_submitted}</dd><dt>比对封存</dt><dd>{batch.review_submitted}</dd>{batch.paired_completed!==undefined&&<><dt>已完成双人标注</dt><dd>{batch.paired_completed} / {batch.selected_ids.length}</dd></>}<dt>全量核实完成</dt><dd>{batch.verification_completed??0}</dd></dl>{batch.blocked_reasons?.map(reason=><p className="notice warm" key={reason}>{reason}</p>)}{canWrite&&batch.workflow_kind==="OBSERVATION"&&(closed?<p className="notice info">本批已进入终态（{batch.state}），复核开放与原始观测复算已锁定；如需重标请按质量处置结果发起新轮。</p>:<div className="form-actions">{batch.sample_ledger?.algorithm_version==="full-dual-cohen-gate.v1"?<p>个人封存后自动进入复核。两席全部复核完成后可复算。</p>:<button className="button" disabled={pending} onClick={()=>void command(`/observation-batches/${id}/release-review`,{},()=>"已开启比对复核，A/B 可进入复核阶段；等待全部复核封存后再复算。")}>核对全批独立封存并开放复核</button>}<button className="button" disabled={pending||batch.sample_ledger?.algorithm_version==="full-dual-cohen-gate.v1"&&(batch.state!=="REVIEW_OPEN"||batch.review_submitted<2*batch.selected_ids.length)} onClick={()=>void command(`/observation-batches/${id}/observe`,{},describeObserve)}>复算原始观测</button></div>)}<BatchActionNotice status={status}/>{!!batch.assignments?.length&&<BatchAssignments batch={batch}/>} {batch.quality&&<div className="notice info"><p>{batch.sample_ledger?.algorithm_version === "full-dual-cohen-gate.v1" ? describeObserve(batch.quality) : <>原κ：{batch.quality.kappa===null?"未定义":batch.quality.kappa}</>}</p><details><summary>查看冻结版本与原始统计记录</summary><pre>{safeText(batch.quality)}</pre></details></div>}</Panel>{canWrite&&<Panel title="登记质量动作"><label>动作<select value={kind} onChange={e=>setKind(e.target.value)}><option value="CALIBRATION">口径校准会</option>{batch.sample_ledger?.algorithm_version!=="full-dual-cohen-gate.v1"&&<option value="EXPAND">扩样记录</option>}<option value="RETURN_TO_S2">整批退S2</option><option value="S2_ACK">登记S2真实接收</option><option value="DISAGREEMENT_REVIEW">内容分歧独立核对</option></select></label><label>动作理由<textarea value={reason} onChange={e=>setReason(e.target.value)}/></label>{kind==="DISAGREEMENT_REVIEW"&&<p className="notice info">证据需绑定unit_index_id、content_revision和resolution（KEEP_SOURCE或REVISION_REQUIRED）。保留原始观测，不用高κ消除内容问题。</p>}{kind==="DISAGREEMENT_REVIEW"&&<><label>分歧题目<select value={disputeUnit} onChange={e=>setDisputeUnit(e.target.value)}><option value="">请选择题目</option>{sourceUnits.data?.units.filter(u=>batch.selected_ids.includes(u.unit_id)).map(u=><option key={u.unit_index_id} value={u.unit_index_id}>{u.unit_id}</option>)}</select></label>
    {selectedUnit&&<p>原始版本 · {selectedUnit.content_revision}</p>}
    <label>分歧处理<select value={resolution} onChange={e=>setResolution(e.target.value)}><option value="">请选择</option><option value="KEEP_SOURCE">维持原稿</option><option value="REVISION_REQUIRED">需要修订</option></select></label></>}
    <label>证据依据或回执<textarea aria-label="受控证据 JSON" value={evidence==="{}"?"":evidence} onChange={e=>setEvidence(e.target.value)} rows={4}/></label><button className="button" disabled={pending||!reason.trim()} onClick={()=>{let parsed:unknown;try{parsed=evidence.trim()&&!evidence.trim().startsWith("{")?{basis:evidence.trim()}:JSON.parse(evidence) as unknown;}catch{setStatus({tone:"danger",text:"操作未完成：受控证据不是合法 JSON，请修正后再提交。"});return;}if(kind==="DISAGREEMENT_REVIEW"&&selectedUnit&&resolution){parsed={...(parsed as Record<string,unknown>),unit_index_id:selectedUnit.unit_index_id,content_revision:selectedUnit.content_revision,resolution};}void command("/quality-actions",{batch_id:id,kind,reason,evidence:parsed},()=>`质量动作 ${kind} 已登记。`);}}>登记实际质量动作</button></Panel>}{canWrite&&<BatchMaintenance batch={batch}/>}
    {canWrite&&["OBSERVED","VERIFICATION_SEALED","RETURNED_TO_S2"].includes(batch.state)&&batch.assignments?.some(row=>row.phase==="REVIEW"&&row.status==="SEALED")&&<FeedbackForBatch batch={batch}/>}{pausePlan}{deletePlan}<Link to={`/v13/imports/${batch.import_id}`}>返回全量与观测总账</Link></>}</QueryState></>;
}

export function V13Tasks() {
  const {importId} = useParams();
  const [search, setSearch] = useSearchParams();
  const selected = search.get("workflow_kind");
  const filter = selected === "VERIFICATION" || selected === "OBSERVATION" ? selected : "ALL";
  const kindQuery = filter === "ALL" ? "" : `workflow_kind=${filter}`;
  const folderSearch = kindQuery ? `?${kindQuery}` : "";
  const folders = useQuery({
    queryKey: ["v13", "task-batches", filter],
    queryFn: ({signal}) => listV2<V13TaskBatch>(`/me/task-batches${folderSearch}`, signal),
    enabled: !importId,
    refetchInterval: 15000,
  });
  const tasks = useQuery({
    queryKey: ["v13", "tasks", importId, filter],
    queryFn: ({signal}) => listV2<V13Task>(`/me/tasks?import_id=${encodeURIComponent(importId ?? "")}${kindQuery ? `&${kindQuery}` : ""}`, signal),
    enabled: Boolean(importId),
    refetchInterval: 15000,
  });
  const query = importId ? tasks : folders;
  const source = tasks.data?.items[0];
  const description = importId
    ? (source?.source_revision ? `来源版本 ${source.source_revision}` : "")
    : "批次按最早分派时间排列。打开批次后可查看本人在该批的题目。";

  return <>
    {importId && <Link to={`/v13/tasks${folderSearch}`}>← 返回批次列表</Link>}
    <PageHeader title={importId ? source?.source_batch_id ?? "批次作业" : "我的核实任务"}
      description={description}
      action={<RefreshButton onClick={() => void query.refetch()}/>}/>
    <div className="filter-tabs">
      {(["ALL", "VERIFICATION", "OBSERVATION"] as const).map(kind => <button type="button" key={kind}
        className={filter === kind ? "active" : ""} aria-pressed={filter === kind}
        onClick={() => setSearch(kind === "ALL" ? {} : {workflow_kind: kind})}>
        {kind === "ALL" ? "全部任务" : kind==="OBSERVATION"?"全量双标与历史观测":kinds[kind]}
      </button>)}
    </div>
    <Panel><QueryState pending={query.isPending} error={query.error}>
      {importId ? (tasks.data?.items.length ? <div className="table-scroll"><table>
        <thead><tr><th>评测单元</th><th>任务类型</th><th>阶段</th><th>状态</th><th>操作</th></tr></thead>
        <tbody>{tasks.data.items.map(task => <tr key={task.id}>
          <td>{task.unit_id}<p>{task.dataset}</p></td>
          <td>{task.full_dual?"全量双标":kinds[task.workflow_kind]}</td>
          <td>{task.phase === "BLIND" ? "独立判断" : "草案比对"}</td>
          <td>{task.paused ? "材料暂停" : task.status === "SEALED" ? "已封存" : task.status === "OPEN" ? "待作业" : task.status}</td>
          <td><Link to={`/v13/tasks/${task.id}`}>{task.status === "SEALED" ? "查看本人封存" : "进入作业"}</Link></td>
        </tr>)}</tbody>
      </table></div> : <Empty title="本批次暂无可作业的任务"/>) :
        (folders.data?.items.length ? <ol className="v13-task-folders">
          {folders.data.items.map((batch, index) => <li key={batch.import_id}>
            <Link to={`/v13/tasks/batches/${encodeURIComponent(batch.import_id)}${folderSearch}`}>
              <Folder size={22} aria-hidden="true"/>
              <span>
                <strong>第 {index + 1} 批 · {batch.source_batch_id}</strong>
                <span className="muted">{batch.source_revision} · 最早分派 {formatTime(batch.first_assigned_at)} · {batch.open_tasks} 条待作业 / 共 {batch.total_tasks} 条</span>
              </span>
              <ChevronRight size={18} aria-hidden="true"/>
            </Link>
          </li>)}
        </ol> : <Empty title="暂无可作业的批次"/>)}
    </QueryState></Panel>
  </>;
}
